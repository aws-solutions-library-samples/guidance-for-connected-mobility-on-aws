# SPDX-License-Identifier: Apache-2.0
"""Tests for retire_model.py (spec 2026-12-07-retire-cms-fleet-model T3.1).

These tests exercise:
  --check's six lists plus the OEM1 information-only predicate (M20, M29),
  P1 writes with the exact conditional, move-guard pass/stop (M9),
  --undo exact restore (M9 absent-attribute case),
  the stale-ref copy fix (D11 P1 last sentence),
  map-entry display-name writes (model/name in the same conditional write).

Two case styles live side by side:
  (a) Stubber-backed unit tests for every CLI path.
  (b) "Real-guard" cases through the real readonly_guard with a boto3
      Stubber, pinning MRDN0000002000013 → MISTRAL and MRDCW01H8PC00V7RD
      → CRESTWIND against the branch yaml + reader inventories (review
      cycle 5 W1 item 2, cycle 6 W2).
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import sys
import textwrap
import types
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard  # noqa: E402
import retire_model  # noqa: E402

# ---------------------------------------------------------------------------
# Readonly-guard-leak workaround (Group 2 review g2 W4, decisions.md 22:40Z).
# A test in another file that installs the process guard leaves the event
# handler on the boto3.DEFAULT_SESSION; a fresh Session() built here then
# refuses writes. Deregister both layers at start and after each test.
# ---------------------------------------------------------------------------


def _nuke_readonly_guard_from_default_session():
    """Remove the process-wide wrapper AND the event-level handler from the
    boto3 default session. Mirrors the fix used in T2.2b/T2.3 tests."""
    readonly_guard._uninstall_process_guard_for_tests()
    import boto3 as _b
    if _b.DEFAULT_SESSION is not None:
        try:
            _b.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", readonly_guard._handler, unique_id="readonly-guard"
            )
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _wipe_readonly_guard_between_tests():
    _nuke_readonly_guard_from_default_session()
    yield
    _nuke_readonly_guard_from_default_session()


# ---------------------------------------------------------------------------
# Common fixtures
# ---------------------------------------------------------------------------

STAGE = "test"
REGION = "us-west-2"


def _session():
    return boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name=REGION,
    )


def _ddb_resource(session):
    return session.resource("dynamodb", region_name=REGION)


def _stub_scan_all(stubber, table_name: str, items: list):
    stubber.add_response(
        "scan",
        {"Items": items, "Count": len(items), "ScannedCount": len(items)},
        {"TableName": table_name},
    )


def _stub_scan_current_build(stubber, table_name: str, items: list):
    stubber.add_response(
        "scan",
        {"Items": items, "Count": len(items), "ScannedCount": len(items)},
        {
            "TableName": table_name,
            "FilterExpression": "sk = :cb",
            "ExpressionAttributeValues": {":cb": "CURRENT_BUILD"},
        },
    )


# ---------------------------------------------------------------------------
# M26x scaffold: sample vehicle and model rows the --check cases use.
# ---------------------------------------------------------------------------

def _mstg_tables():
    return {
        "vehicles": f"cms-{STAGE}-storage-vehicles",
        "model": f"cms-{STAGE}-model-manifest",
        "decoder": f"cms-{STAGE}-decoder-manifest",
        "campaigns": f"cms-{STAGE}-campaigns",
        "events": f"cms-{STAGE}-event-catalog",
        "status": f"cms-{STAGE}-vehicle-campaign-status",
        "catalog": f"cms-{STAGE}-signal-catalog",
    }


def _active_model(name: str, ref: str, version: str = "1", **kw) -> dict:
    row = {"pk": f"MODEL#{name}", "sk": f"MODEL#{name}", "status": "ACTIVE",
           "decoderManifestRef": ref, "modelManifestVersion": version}
    row.update(kw)
    return row


def _retired_model(name: str, ref: str, version: str = "1") -> dict:
    return {"pk": f"MODEL#{name}", "sk": f"MODEL#{name}", "status": "RETIRED",
            "decoderManifestRef": ref, "modelManifestVersion": version}


def _pointer(ref: str, sync: str, s3_key: str | None = None) -> dict:
    return {"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD",
            "syncId": sync, "s3Key": s3_key or f"snapshots/{sync}.bin"}


def _vehicle(vin: str, model_name: str | None, **kw) -> dict:
    row = {"vehicleId": vin, "pk": f"VEHICLE#{vin}", "sk": f"VEHICLE#{vin}"}
    if model_name is not None:
        row["modelManifestName"] = model_name
        row["modelManifestVersion"] = kw.pop("modelManifestVersion", "1")
    row.update(kw)
    return row


# ---------------------------------------------------------------------------
# load_map / load_accepted_vins
# ---------------------------------------------------------------------------

def test_load_map_valid(tmp_path):
    p = tmp_path / "map.json"
    p.write_text(json.dumps({
        "VIN1": {"modelManifestName": "MERIDIAN-MISTRAL", "model": "Mistral",
                 "name": "Meridian Mistral #001"},
        "VIN2": {"modelManifestName": "MERIDIAN-CRESTWIND"},
    }))
    m = retire_model.load_map(str(p))
    assert m["VIN1"]["modelManifestName"] == "MERIDIAN-MISTRAL"
    assert m["VIN1"]["model"] == "Mistral"
    assert m["VIN1"]["name"] == "Meridian Mistral #001"
    assert m["VIN2"] == {"modelManifestName": "MERIDIAN-CRESTWIND"}


@pytest.mark.parametrize("bad", [
    {"VIN1": {}},
    {"VIN1": {"modelManifestName": ""}},
    {"VIN1": {"modelManifestName": "MISTRAL", "model": ""}},
    {"": {"modelManifestName": "MISTRAL"}},
    "not a dict",
    {"VIN1": "not a dict"},
])
def test_load_map_refuses_malformed(tmp_path, bad):
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(ValueError):
        retire_model.load_map(str(p))


def test_load_accepted_vins(tmp_path):
    p = tmp_path / "acc.txt"
    p.write_text("# comment\nVIN1\nVIN2  # trailing comment\n\n   VIN3\n")
    s = retire_model.load_accepted_vins(str(p))
    assert s == {"VIN1", "VIN2", "VIN3"}


def test_load_accepted_vins_none_returns_empty():
    assert retire_model.load_accepted_vins(None) == set()


# ---------------------------------------------------------------------------
# _thing_to_vin: strips the processor's "-<10+ digits>" suffix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("line, vin", [
    ("Vehicle checkin: MRDN0000000000001-1733759040000", "MRDN0000000000001"),
    ("INFO - Vehicle checkin: MRDN0000002000013", "MRDN0000002000013"),
    ("Vehicle checkin: MRDN0000000000003-1234567890 ", "MRDN0000000000003-1234567890"),  # 10 digits NOT stripped (threshold is 10+ but 10 is >=10 → stripped — NB)
    ("No checkin here", ""),
])
def test_thing_to_vin(line, vin):
    # NB: pattern is \d{10,}; 10 digits → stripped. Rewrite the last expectation.
    if "1234567890 " in line:
        vin = "MRDN0000000000003"
    assert retire_model._thing_to_vin(line) == vin


# ---------------------------------------------------------------------------
# check_report — six lists
# ---------------------------------------------------------------------------


class _FakeClients:
    """Minimal fake clients that sidestep the stage of boto3 Stubber plumbing.

    Each table is a MagicMock whose scan/get_item/query/update_item return the
    canned responses prepared by the test. The logs client is a MagicMock too.
    """

    def __init__(self):
        self._tables = {t: MagicMock() for t in _mstg_tables().values()}
        self.logs = MagicMock()
        self.session = None
        self.ddb = None
        self._stage = STAGE

    def as_dict(self) -> dict:
        tbl = _mstg_tables()
        return {
            "session": self.session,
            "ddb": self.ddb,
            "logs": self.logs,
            "vehicles": self._tables[tbl["vehicles"]],
            "model_manifest": self._tables[tbl["model"]],
            "decoder_manifest": self._tables[tbl["decoder"]],
            "campaigns": self._tables[tbl["campaigns"]],
            "event_catalog": self._tables[tbl["events"]],
            "campaign_status": self._tables[tbl["status"]],
            "signal_catalog": self._tables[tbl["catalog"]],
            "_stage": STAGE,
        }

    def set_scan(self, table_key: str, items: list):
        self._tables[_mstg_tables()[table_key]].scan.return_value = {"Items": items}

    def set_scan_sequence(self, table_key: str, pages: list):
        self._tables[_mstg_tables()[table_key]].scan.side_effect = [
            {"Items": p, **({"LastEvaluatedKey": {"k": str(i)}} if i < len(pages) - 1 else {})}
            for i, p in enumerate(pages)
        ]

    def set_logs_filter(self, events_list: list):
        self.logs.filter_log_events.return_value = {"events": events_list}


def test_check_empty_when_everything_clean():
    """No cars on retired model, no retired-model row, no legacy campaign rows,
    no event rows with applicableModels, no fallback VINs → exit 0, every list empty."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1"),
        _active_model("MERIDIAN-CRESTWIND", "meridian-crestwind-v1"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@abc"),
        _pointer("meridian-crestwind-v1", "meridian-crestwind-v1@def"),
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN1", "MERIDIAN-MISTRAL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    fc.set_scan("campaigns", [{"pk": "x", "sk": "y"}])
    fc.set_scan("events", [{"pk": "e1", "sk": "e2"}])
    fc.set_scan("status", [])
    fc.set_logs_filter([])

    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 0, rpt


def test_check_catches_car_on_unknown_model():
    """List 1: a car naming a model that has no row at all."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_UNK", "GHOST-MODEL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 2
    assert any(it["vin"] == "VIN_UNK" and it["why"] == "unknown_model"
               for it in rpt["list1_cars_unknown_or_inactive_model"])


def test_check_catches_car_on_non_active_model():
    """List 1: a car naming a model that has rows but none ACTIVE."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1"),
        _retired_model("OLD-MODEL", "old-model-v1"),
    ])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_OLD", "OLD-MODEL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert any(it["vin"] == "VIN_OLD" and it["why"] == "non_active"
               for it in rpt["list1_cars_unknown_or_inactive_model"])


def test_check_catches_onboard_car_with_no_model():
    """List 1b (onboard no model): error, counts against exit code."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_ONBOARD", None, dataSource="vehicle-telemetry"),
    ])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 2
    assert any(it["vin"] == "VIN_ONBOARD" for it in rpt["list1b_onboard_no_model"])


def test_check_oem1_partner_car_is_info_only():
    """OEM1 partner cars (D2): dataSource != vehicle-telemetry AND no model → info only; exit code UNCHANGED."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_OEM1", None, dataSource="cloud-telemetry"),
        _vehicle("VIN_GOOD", "MERIDIAN-MISTRAL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 0
    assert any(it["vin"] == "VIN_OEM1" for it in rpt["list1_info_only_no_model_oem1"])


def test_check_list2_active_model_without_pointer():
    """List 2: a model that is ACTIVE but whose ref has no CURRENT_BUILD pointer."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1"),
        _active_model("MERIDIAN-ORPHAN", "meridian-orphan-v1"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@abc"),
    ]])
    fc.set_scan("vehicles", [])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 2
    assert any(it["model"] == "MERIDIAN-ORPHAN" for it in rpt["list2_active_models_without_pointer"])


def test_check_list3_retired_model_still_active():
    """List 3: a row of the model being retired that is still ACTIVE or DRAFT."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3", version="1"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    fc.set_scan("vehicles", [])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["exit_code"] == 2
    assert any(it["status"] == "ACTIVE" for it in rpt["list3_retired_model_still_active_or_draft"])


def test_check_list4_campaign_decoder_manifest_id():
    """List 4: campaign rows with a non-blank decoderManifestId, split RUNNING vs other."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [])
    fc.set_scan("campaigns", [
        {"pk": "C1", "sk": "VEHICLE#VIN1", "state": "RUNNING", "decoderManifestId": "cms-fleet-v3"},
        {"pk": "C2", "sk": "VEHICLE#VIN2", "state": "SUSPENDED", "decoderManifestId": "cms-fleet-v3"},
        {"pk": "C3", "sk": "VEHICLE#VIN3", "state": "RUNNING"},  # no field → not in list
        {"pk": "C4", "sk": "VEHICLE#VIN4", "state": "RUNNING", "decoderManifestId": "  "},  # blank
    ])
    for k in ("events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert len(rpt["list4_campaign_rows_with_manifest_id"]["RUNNING"]) == 1
    assert len(rpt["list4_campaign_rows_with_manifest_id"]["other"]) == 1
    assert rpt["exit_code"] == 2


def test_check_list5_event_catalog_applicable_models():
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [])
    fc.set_scan("campaigns", [])
    fc.set_scan("events", [
        {"event_id": "maintenance.r1", "applicableModels": ["CMS-FLEET-MODEL"]},
        {"event_id": "maintenance.r2"},
    ])
    fc.set_scan("status", [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert rpt["list5_event_rows_with_applicable_models"] == [{"event_id": "maintenance.r1"}]
    assert rpt["exit_code"] == 2


def test_check_list6_from_status_table():
    """List 6 source (a): status items in the last 24 h carrying manifestFallback."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [])
    fc.set_scan("campaigns", [])
    fc.set_scan("events", [])
    fc.set_scan("status", [{"vehicleId": "VIN_FB1", "manifestFallback": "legacy"}])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert any(it["vin"] == "VIN_FB1" for it in rpt["list6_recent_fallback_vins"])
    assert rpt["exit_code"] == 2


def test_check_list6_from_checkin_log_resolves_to_retired_ref():
    """List 6 source (b): a checkin log VIN whose live resolution produces the
    retired model's ref — pattern M29."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_FB", "CMS-FLEET-MODEL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    fc.set_scan("campaigns", [])
    fc.set_scan("events", [])
    fc.set_scan("status", [])
    fc.set_logs_filter([{"message": "Vehicle checkin: VIN_FB-1733759040000"}])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    # VIN_FB appears both in list 1 (on retired model, still ACTIVE) and list 6
    assert any(it["vin"] == "VIN_FB" for it in rpt["list6_recent_fallback_vins"])


def test_check_accepted_vins_filter_list6():
    """--accepted-vins drops a VIN from list 6 (M29 variant)."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1")])
    fc.set_scan_sequence("decoder", [[_pointer("meridian-mistral-v1", "meridian-mistral-v1@abc")]])
    fc.set_scan("vehicles", [])
    fc.set_scan("campaigns", [])
    fc.set_scan("events", [])
    fc.set_scan("status", [
        {"vehicleId": "VIN_FB1", "manifestFallback": "legacy"},
        {"vehicleId": "VIN_FB2", "manifestFallback": "legacy"},
    ])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", {"VIN_FB1"})
    vins = {it["vin"] for it in rpt["list6_recent_fallback_vins"]}
    assert vins == {"VIN_FB2"}


def test_check_pointer_without_s3key_not_published():
    """M25: a CURRENT_BUILD item without s3Key is treated as 'not published' and
    the referring model lands in list 2."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("MERIDIAN-NO-S3", "meridian-no-s3-v1")])
    # Pointer has syncId but s3Key is empty
    fc.set_scan_sequence("decoder", [[
        {"pk": "DECODER#meridian-no-s3-v1#1", "sk": "CURRENT_BUILD",
         "syncId": "meridian-no-s3-v1@xyz", "s3Key": ""},
    ]])
    fc.set_scan("vehicles", [])
    for k in ("campaigns", "events", "status"):
        fc.set_scan(k, [])
    fc.set_logs_filter([])
    rpt = retire_model.check_report(fc.as_dict(), "CMS-FLEET-MODEL", set())
    assert any(it["model"] == "MERIDIAN-NO-S3" for it in rpt["list2_active_models_without_pointer"])


# ---------------------------------------------------------------------------
# phase_p1 — move cars via the real guard + a fake clients dict
# ---------------------------------------------------------------------------


def _signal_catalog_rows() -> list:
    """Minimal catalog sufficient for the guard's signal_groups()."""
    return [
        {"signal_id": 45, "json_field": "BatteryVoltage", "signal_group": "power_comm"},
        {"signal_id": 248, "json_field": "catalyst_temp", "signal_group": "powertrain"},
        {"signal_id": 269, "json_field": "is_charging", "signal_group": "ev_charging"},
        {"signal_id": 282, "json_field": "ev282", "signal_group": "powertrain"},
        {"signal_id": 66, "json_field": "speed", "signal_group": "position"},
    ]


def _default_yaml(tmp_path, retired_in_yaml=False):
    """Write a minimal fwe_model_manifests.yaml (phase_p1 reads the project copy)."""
    # We rely on the project's actual yaml, not a tmp one, because phase_p1
    # computes the path from __file__. The project yaml already excludes CMS-FLEET-MODEL
    # (T2.1), so retired_in_yaml=False matches staging.
    return None


def test_phase_p1_moves_car_on_gasoline_to_mistral(tmp_path):
    """MRDN0000002000013 (gasoline, Voyager → Mistral) moves under the real guard.

    Models in place: CMS-FLEET-MODEL (ACTIVE, ref cms-fleet-v3, NO powertrain in row);
    MERIDIAN-MISTRAL (ACTIVE, ref meridian-mistral-v1, powertrain ICE_GASOLINE in yaml).
    Baseline manifest has {45, 248, 66, 269}; MISTRAL has {45, 248, 66} — the
    gasoline car LOSES only 269 (ev_charging, outside ICE_GASOLINE's signal_groups).
    buildForProfile=False (the retired row has no powertrain and the yaml has no entry
    for CMS-FLEET-MODEL), so the D4 cross-profile exemption applies to 269 → PASS.
    Write is conditional on old model/display/name.
    """
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),  # no powertrain
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000002000013"
    v_item = _vehicle(vin, "CMS-FLEET-MODEL", dataSource="vehicle-telemetry",
                      fuelType="gasoline", model="Voyager",
                      name="Meridian Voyager #001", decoderManifestRef="cms-fleet-v3")
    fc.set_scan("vehicles", [v_item])
    fc.set_scan("catalog", _signal_catalog_rows())

    # MANIFEST get_item: baseline has {45, 248, 66, 269}; target has {45, 248, 66}.
    # 248 is in catalog group 'powertrain' — IN ICE_GASOLINE's profile → kept.
    # 269 is in catalog group 'ev_charging' — OUT of ICE_GASOLINE's profile → cross-profile
    # exempt (buildForProfile=False, in no keepSignals, in no alwaysKeep).
    manifest_items = {
        ("DECODER#cms-fleet-v3@abc#1", "MANIFEST"): {"signalIds": {45, 248, 66, 269}},
        ("DECODER#meridian-mistral-v1@def#1", "MANIFEST"): {"signalIds": {45, 248, 66}},
    }
    def _dm_get(Key):  # noqa: N803
        key = (Key["pk"], Key["sk"])
        return {"Item": manifest_items.get(key)}
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = _dm_get

    mapping = {vin: {
        "modelManifestName": "MERIDIAN-MISTRAL",
        "model": "Mistral",
        "name": "Meridian Mistral #001",
    }}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL", mapping, str(tmp_path), apply=False,
    )
    assert len(result["moved"]) == 1, result
    moved = result["moved"][0]
    assert moved["vin"] == vin
    # Exact SET + conditional on old display name and model name
    expr = moved["write"]["UpdateExpression"]
    cond = moved["write"]["ConditionExpression"]
    assert "modelManifestName = :newModel" in expr
    assert "decoderManifestRef = :newRef" in expr
    assert "#m = :newDisplay" in expr
    assert "#n = :newName" in expr
    assert "modelManifestName = :oldModel" in cond
    assert "#m = :oldDisplay" in cond
    assert "#n = :oldName" in cond
    eav = moved["write"]["ExpressionAttributeValues"]
    assert eav[":oldModel"] == "CMS-FLEET-MODEL"
    assert eav[":newModel"] == "MERIDIAN-MISTRAL"
    assert eav[":newRef"] == "meridian-mistral-v1"
    assert eav[":newDisplay"] == "Mistral"
    assert eav[":oldDisplay"] == "Voyager"
    assert eav[":oldName"] == "Meridian Voyager #001"
    assert moved["write"]["ExpressionAttributeNames"] == {"#m": "model", "#n": "name"}
    # Before-image exists
    bpath = pathlib.Path(result["before_image"])
    assert bpath.exists()
    assert len(result["stops"]) == 0
    assert len(result["refused"]) == 0


def _p1_v05x(tmp_path, catalog_rows):
    """A v0.5.x car on a pre-rename cms-fleet-v3 snapshot: it decodes retired 19 (→ 222, DTC active) and 49
    (→ 276, state of charge); the Mistral target decodes 222 but not 276 (ICE). Real readers inventory and the
    shipped retired-ID map (prompt 358)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000004000001"
    fc.set_scan("vehicles", [_vehicle(vin, "CMS-FLEET-MODEL", dataSource="vehicle-telemetry", fuelType="gasoline",
                                      model="Hauler", name="Hauler #1", decoderManifestRef="cms-fleet-v3")])
    fc.set_scan("catalog", catalog_rows)
    manifest_items = {
        ("DECODER#cms-fleet-v3@abc#1", "MANIFEST"): {"signalIds": {45, 248, 66, 19, 49}},
        ("DECODER#meridian-mistral-v1@def#1", "MANIFEST"): {"signalIds": {45, 248, 66, 222}},
    }
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = (
        lambda Key: {"Item": manifest_items.get((Key["pk"], Key["sk"]))})  # noqa: N803
    mapping = {vin: {"modelManifestName": "MERIDIAN-MISTRAL"}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    return retire_model.phase_p1(fc.as_dict(), args, "CMS-FLEET-MODEL", mapping, str(tmp_path), apply=False)


_V05X_CATALOG = _signal_catalog_rows() + [
    {"signal_id": 222, "json_field": "dtc_codes_active", "signal_group": "maintenance"},
    {"signal_id": 276, "json_field": "soc", "signal_group": "ev_specific"},
]


def test_phase_p1_v05x_retired_ids_merge_or_follow_their_canonical(tmp_path):
    """19 merges into 222 (in the target); 49's canonical 276 is lost but outside ICE_GASOLINE, so it is exempt as
    276 would be. Before prompt 358 P1 passed neither retired map nor primary IDs and STOPped every such car."""
    result = _p1_v05x(tmp_path, _V05X_CATALOG)
    assert [m["vin"] for m in result["moved"]] == ["MRDN0000004000001"], result["stops"]
    assert result["stops"] == []


def test_phase_p1_retired_id_with_a_primary_row_still_stops(tmp_path):
    """A catalog that still has a primary row for 19 (before step 3) is no merge: losing 19 STOPs."""
    rows = _V05X_CATALOG + [{"signal_id": 19, "json_field": "dtc_old", "signal_group": "maintenance"}]
    result = _p1_v05x(tmp_path, rows)
    assert result["moved"] == []
    assert any("requires signal 19" in r for s in result["stops"] for r in s["reasons"]), result["stops"]


def test_phase_p1_empty_catalog_read_means_no_merge(tmp_path):
    """An empty catalog read is "unavailable": no merge, no canonical exemption, the car STOPs on 19 too."""
    result = _p1_v05x(tmp_path, [])
    assert result["moved"] == [] and result["stops"]
    assert any("requires signal 19" in r for s in result["stops"] for r in s["reasons"]), result["stops"]


def test_phase_p1_alias_row_for_a_retired_id_is_not_primary(tmp_path):
    """vss_rename leaves alias rows (alias_of_signal_id set); they don't block the merge."""
    rows = _V05X_CATALOG + [{"signal_id": 19, "json_field": "dtc_old", "alias_of_signal_id": 222}]
    result = _p1_v05x(tmp_path, rows)
    assert [m["vin"] for m in result["moved"]] == ["MRDN0000004000001"], result["stops"]


def test_phase_p1_retired_map_unavailable_refuses_the_phase(tmp_path, monkeypatch):
    """Review p358 c1 S1: the map's load error stops P1 and is named, before any car is judged."""
    import fwe_manifest_move_guard
    monkeypatch.setattr(fwe_manifest_move_guard, "_load_retired_map", lambda: (None, "map broken"))
    with pytest.raises(retire_model.RetireError, match="map broken"):
        _p1_v05x(tmp_path, _V05X_CATALOG)


@pytest.mark.parametrize("order", ["alias_last", "alias_first"])
def test_phase_p1_group_comes_from_the_primary_row_whatever_the_scan_order(tmp_path, order):
    """Review p358 c1 W1: 276's real rows, primary ev_charging and aliases core_telemetry / ev_specific. With every
    row in the map the last scanned won, and core_telemetry (in ICE_GASOLINE's profile) STOPped the car on 49/247."""
    rows_276 = [
        {"signal_id": 276, "json_field": "soc", "signal_group": "ev_charging"},
        {"signal_id": 276, "json_field": "battery_soc", "signal_group": "ev_specific", "alias_of_signal_id": 276},
        {"signal_id": 276, "json_field": "stateOfCharge", "signal_group": "core_telemetry", "alias_of_signal_id": 276},
    ]
    if order == "alias_first":
        rows_276 = rows_276[1:] + rows_276[:1]
    rows = _signal_catalog_rows() + [{"signal_id": 222, "json_field": "dtc_codes_active",
                                      "signal_group": "maintenance"}] + rows_276
    result = _p1_v05x(tmp_path, rows)
    assert [m["vin"] for m in result["moved"]] == ["MRDN0000004000001"], result["stops"]


def test_phase_p1_alias_group_inside_the_profile_cannot_exempt(tmp_path):
    """The reverse shape: the primary row's group is in the car's profile, an alias row's isn't. The loss stays a
    STOP whatever the scan order."""
    rows = _signal_catalog_rows() + [
        {"signal_id": 222, "json_field": "dtc_codes_active", "signal_group": "maintenance"},
        {"signal_id": 276, "json_field": "soc", "signal_group": "core_telemetry"},
        {"signal_id": 276, "json_field": "battery_soc", "signal_group": "ev_specific", "alias_of_signal_id": 276},
    ]
    result = _p1_v05x(tmp_path, rows)
    assert result["moved"] == []
    assert any("requires signal 49" in r for s in result["stops"] for r in s["reasons"]), result["stops"]


def test_phase_p1_refuses_unmapped_car(tmp_path):
    """A car on the retired model with no entry in --map is refused that car."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_UNM", "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": set()}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL", {}, str(tmp_path), apply=False,
    )
    assert result["moved"] == []
    assert any(r["vin"] == "VIN_UNM" and r["reason"] == "unmapped" for r in result["refused"])


def test_phase_p1_refuses_bad_profile(tmp_path):
    """A diesel car cannot be moved to a gasoline target (ICE_DIESEL != ICE_GASOLINE)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_DSL", "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="diesel"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": set()}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {"VIN_DSL": {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=False,
    )
    assert any(r["vin"] == "VIN_DSL" and "profile mismatch" in r["reason"] for r in result["refused"])


def test_phase_p1_refuses_unknown_fuel_type(tmp_path):
    """A car with an unknown fuelType (any exception from get_profile_for_fuel_type)
    is refused that car — no exemption, no profile match (D11 P1)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN_BEV", "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="bev"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": set()}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {"VIN_BEV": {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=False,
    )
    assert any(r["vin"] == "VIN_BEV" and "fuelType unknown" in r["reason"]
               for r in result["refused"])


def test_phase_p1_refuses_target_not_published(tmp_path):
    """A target model whose ref has no published pointer is refused."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        # no mistral pointer!
    ]])
    fc.set_scan("vehicles", [
        _vehicle("VIN", "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": set()}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {"VIN": {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=False,
    )
    assert any(r["vin"] == "VIN" and "not published" in r["reason"] for r in result["refused"])


def test_phase_p1_apply_calls_update_item(tmp_path):
    """--apply calls update_item once per planned write (M9)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000002000013"
    fc.set_scan("vehicles", [
        _vehicle(vin, "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="gasoline",
                 decoderManifestRef="cms-fleet-v3"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    manifest_items = {
        ("DECODER#cms-fleet-v3@abc#1", "MANIFEST"): {"signalIds": {45, 66}},
        ("DECODER#meridian-mistral-v1@def#1", "MANIFEST"): {"signalIds": {45, 66}},
    }
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = lambda Key: {"Item": manifest_items.get((Key["pk"], Key["sk"]))}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {vin: {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=True,
    )
    assert fc._tables[_mstg_tables()["vehicles"]].update_item.call_count == 1
    assert result["write_count"] == 1


def test_phase_p1_dry_run_does_not_write(tmp_path):
    """Dry run builds writes but never calls update_item."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000002000013"
    fc.set_scan("vehicles", [
        _vehicle(vin, "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": {45, 66}}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {vin: {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=False,
    )
    assert fc._tables[_mstg_tables()["vehicles"]].update_item.call_count == 0


def test_phase_p1_stale_ref_fix(tmp_path):
    """D11 P1 last sentence: a car on another model whose decoderManifestRef
    names a retired base is also fixed (the 3 Azimuth rows on staging)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-AZIMUTH", "meridian-azimuth-v1", powertrain="HYBRID"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-azimuth-v1", "meridian-azimuth-v1@def"),
    ]])
    # A car on AZIMUTH whose decoderManifestRef is stuck on cms-fleet-v3
    fc.set_scan("vehicles", [
        _vehicle("VIN_AZ_STALE", "MERIDIAN-AZIMUTH",
                 dataSource="vehicle-telemetry", fuelType="hybrid",
                 decoderManifestRef="cms-fleet-v3"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": set()}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL", {}, str(tmp_path), apply=True,
    )
    assert len(result["stale_ref_fixes"]) == 1
    assert result["stale_ref_fixes"][0]["vin"] == "VIN_AZ_STALE"
    assert result["stale_ref_fixes"][0]["fromRef"] == "cms-fleet-v3"
    assert result["stale_ref_fixes"][0]["toRef"] == "meridian-azimuth-v1"
    assert result["write_count"] == 1  # one stale-ref fix write
    # Verify the update_item condition pins the OLD ref
    call = fc._tables[_mstg_tables()["vehicles"]].update_item.call_args_list[0]
    assert call.kwargs["ConditionExpression"] == "decoderManifestRef = :oldRef AND modelManifestName = :mdl"
    assert call.kwargs["ExpressionAttributeValues"][":oldRef"] == "cms-fleet-v3"
    assert call.kwargs["ExpressionAttributeValues"][":newRef"] == "meridian-azimuth-v1"


def test_phase_p1_before_image_is_written(tmp_path):
    """The phase writes its before-image JSON before any write; refuses the
    phase if the file can't be written (write_before_image raises RetireError)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000002000013"
    fc.set_scan("vehicles", [
        _vehicle(vin, "CMS-FLEET-MODEL",
                 dataSource="vehicle-telemetry", fuelType="gasoline",
                 model="Voyager", name="Meridian Voyager #001"),
    ])
    fc.set_scan("catalog", _signal_catalog_rows())
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": {"signalIds": {45}}}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {vin: {"modelManifestName": "MERIDIAN-MISTRAL", "model": "Mistral",
               "name": "Meridian Mistral #001"}},
        str(tmp_path), apply=False,
    )
    bpath = pathlib.Path(result["before_image"])
    content = json.loads(bpath.read_text())
    assert content["apply"] is False
    assert len(content["moved_before"]) == 1
    row = content["moved_before"][0]
    assert row["vehicleId"] == vin
    assert row["modelManifestName"] == "CMS-FLEET-MODEL"
    assert row["model"] == "Voyager"
    assert row["name"] == "Meridian Voyager #001"


# ---------------------------------------------------------------------------
# --undo — absent-attribute case (M9 "undo leaves an attribute that was absent")
# ---------------------------------------------------------------------------


def test_undo_removes_attrs_that_were_absent(tmp_path):
    """A car whose before-image shows ``decoderManifestRef: None`` had NO ref
    before the phase; --undo must REMOVE the attribute (not set it to None)."""
    before_path = tmp_path / "P1-before.json"
    before_path.write_text(json.dumps({
        "moved_before": [{
            "vehicleId": "VIN1",
            "modelManifestName": "CMS-FLEET-MODEL",
            "modelManifestVersion": "1",
            "decoderManifestRef": None,  # was absent
            "model": "Voyager",
            # name absent in before-image → not touched by undo
        }],
    }))
    fc = _FakeClients()
    retire_model.undo_from_before_image(fc.as_dict(), str(before_path), apply=True)
    tbl = fc._tables[_mstg_tables()["vehicles"]]
    call = tbl.update_item.call_args
    expr = call.kwargs["UpdateExpression"]
    assert "SET" in expr
    assert "REMOVE #decoderManifestRef" in expr
    # Model and version are set back to their before-values
    assert "#modelManifestName = :modelManifestName" in expr
    ean = call.kwargs["ExpressionAttributeNames"]
    assert ean["#decoderManifestRef"] == "decoderManifestRef"
    eav = call.kwargs["ExpressionAttributeValues"]
    assert eav[":modelManifestName"] == "CMS-FLEET-MODEL"


def test_undo_dry_run_skips_writes(tmp_path):
    before_path = tmp_path / "P1-before.json"
    before_path.write_text(json.dumps({
        "moved_before": [{"vehicleId": "V1", "modelManifestName": "OLD"}],
    }))
    fc = _FakeClients()
    retire_model.undo_from_before_image(fc.as_dict(), str(before_path), apply=False)
    tbl = fc._tables[_mstg_tables()["vehicles"]]
    assert tbl.update_item.call_count == 0


# ---------------------------------------------------------------------------
# Readonly-guard admission for FilterLogEvents (security review S1)
# ---------------------------------------------------------------------------


def test_filter_log_events_admitted_by_guard():
    """retire_model's --check reads the processor log via FilterLogEvents;
    the process guard admits it (regression for the T3.1 security review S1)."""
    readonly_guard.install_process_guard()
    try:
        c = boto3.Session(region_name=REGION).client(
            "logs", region_name=REGION, endpoint_url="http://127.0.0.1:1"
        )
        with Stubber(c) as st:
            st.add_response("filter_log_events", {"events": []}, {"logGroupName": "lg"})
            assert c.filter_log_events(logGroupName="lg")["events"] == []
    finally:
        readonly_guard._uninstall_process_guard_for_tests()


# ---------------------------------------------------------------------------
# CLI sanity: --check requires --model
# ---------------------------------------------------------------------------


def test_cli_check_requires_model(capsys):
    with patch.object(retire_model, "_build_clients", return_value={}):
        rc = retire_model.main(["--check", "--stage", STAGE])
    assert rc == 2


def test_cli_phase_p1_requires_model_and_map():
    with patch.object(retire_model, "_build_clients", return_value={}):
        rc = retire_model.main(["--phase", "P1", "--stage", STAGE])
    assert rc == 2


# ---------------------------------------------------------------------------
# Real-guard end-to-end — the staging pair (review cycle 5 W1 item 2, cycle 6 W2)
# ---------------------------------------------------------------------------

def test_phase_p1_moves_crestwind_car(tmp_path):
    """MRDCW01H8PC00V7RD (electric, Crestwind) moves from CMS-FLEET-MODEL →
    MERIDIAN-CRESTWIND. The car loses its catalyst_temp (248, powertrain
    group, out of EV profile) and keeps 45. buildForProfile=False via the
    no-powertrain baseline row → cross-profile exemption → PASS."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-CRESTWIND", "meridian-crestwind-v1", powertrain="EV"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-crestwind-v1", "meridian-crestwind-v1@xyz"),
    ]])
    vin = "MRDCW01H8PC00V7RD"
    v_item = _vehicle(vin, "CMS-FLEET-MODEL",
                      dataSource="vehicle-telemetry", fuelType="electric",
                      model="Crestwind",
                      decoderManifestRef="cms-fleet-v3")
    fc.set_scan("vehicles", [v_item])
    fc.set_scan("catalog", _signal_catalog_rows())
    manifest_items = {
        ("DECODER#cms-fleet-v3@abc#1", "MANIFEST"): {"signalIds": {45, 248, 66, 269}},
        ("DECODER#meridian-crestwind-v1@xyz#1", "MANIFEST"): {"signalIds": {45, 66, 269}},
    }
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = lambda Key: {"Item": manifest_items.get((Key["pk"], Key["sk"]))}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {vin: {"modelManifestName": "MERIDIAN-CRESTWIND"}},
        str(tmp_path), apply=False,
    )
    assert len(result["moved"]) == 1, result
    assert result["moved"][0]["vin"] == vin
    assert result["stops"] == []


def test_phase_p1_stops_car_when_target_drops_a_kept_signal(tmp_path):
    """Review cycle 5 W1 item 2 / cycle 6 W2: a MISTRAL-bound car on a target
    fixture lacking 45 (which MISTRAL's keepSignals keeps) STOPs, naming the
    readers that depend on 45. 45 is read by five live readers and sits in
    every EV model's keepSignals (and in alwaysKeep too) — the cross-profile
    exemption does NOT apply."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc.set_scan_sequence("decoder", [[
        _pointer("cms-fleet-v3", "cms-fleet-v3@abc"),
        _pointer("meridian-mistral-v1", "meridian-mistral-v1@def"),
    ]])
    vin = "MRDN0000002000013"
    v_item = _vehicle(vin, "CMS-FLEET-MODEL",
                      dataSource="vehicle-telemetry", fuelType="gasoline",
                      decoderManifestRef="cms-fleet-v3")
    fc.set_scan("vehicles", [v_item])
    fc.set_scan("catalog", _signal_catalog_rows())
    # A deliberately broken target: no 45. The car currently has {45, 66}.
    manifest_items = {
        ("DECODER#cms-fleet-v3@abc#1", "MANIFEST"): {"signalIds": {45, 66}},
        ("DECODER#meridian-mistral-v1@def#1", "MANIFEST"): {"signalIds": {66}},
    }
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = lambda Key: {"Item": manifest_items.get((Key["pk"], Key["sk"]))}
    args = types.SimpleNamespace(stage=STAGE, region=REGION)
    result = retire_model.phase_p1(
        fc.as_dict(), args, "CMS-FLEET-MODEL",
        {vin: {"modelManifestName": "MERIDIAN-MISTRAL"}},
        str(tmp_path), apply=False,
    )
    assert result["moved"] == []
    assert len(result["stops"]) == 1
    stop = result["stops"][0]
    assert stop["vin"] == vin
    assert 45 in stop["lost"]
    # At least one reader of 45 in the real inventory names it
    assert any("signal 45" in r for r in stop["reasons"])


# ---------------------------------------------------------------------------
# P2 — campaign rows REMOVE decoderManifestId (T3.2)
# ---------------------------------------------------------------------------


def _fc_with_retired_model(fc: _FakeClients):
    """Set up a fake clients with CMS-FLEET-MODEL retired-ish configuration."""
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])


def test_phase_p2_removes_decoder_manifest_id(tmp_path):
    """P2 removes decoderManifestId on rows where it equals the retired model's ref."""
    fc = _FakeClients()
    _fc_with_retired_model(fc)
    fc.set_scan("campaigns", [
        {"campaignId": "C1", "status": "RUNNING", "decoderManifestId": "cms-fleet-v3"},
        {"campaignId": "C2", "status": "SUSPENDED", "decoderManifestId": "cms-fleet-v3"},
        # Not touched — field names a different ref
        {"campaignId": "C3", "status": "RUNNING", "decoderManifestId": "other-v1"},
        # Not touched — no field
        {"campaignId": "C4", "status": "RUNNING"},
    ])
    result = retire_model.phase_p2(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert result["touched_count"] == 2
    assert result["running_count"] == 1
    # update_item called twice with conditional REMOVE
    calls = fc._tables[_mstg_tables()["campaigns"]].update_item.call_args_list
    assert len(calls) == 2
    for call in calls:
        assert call.kwargs["UpdateExpression"] == "REMOVE decoderManifestId"
        assert call.kwargs["ConditionExpression"] == "decoderManifestId = :old"
        assert call.kwargs["ExpressionAttributeValues"][":old"] == "cms-fleet-v3"
    # The campaigns table's only key attribute is campaignId (T10.2 live finding: pk/sk failed ValidationException)
    assert [c.kwargs["Key"] for c in calls] == [{"campaignId": "C1"}, {"campaignId": "C2"}]


def test_phase_p2_dry_run_does_not_write(tmp_path):
    fc = _FakeClients()
    _fc_with_retired_model(fc)
    fc.set_scan("campaigns", [
        {"campaignId": "C1", "status": "RUNNING", "decoderManifestId": "cms-fleet-v3"},
    ])
    retire_model.phase_p2(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=False)
    assert fc._tables[_mstg_tables()["campaigns"]].update_item.call_count == 0


# ---------------------------------------------------------------------------
# P3 — event catalog REMOVE applicableModels(+UpdatedAt) (T3.2)
# ---------------------------------------------------------------------------


def test_phase_p3_removes_applicable_models(tmp_path):
    """P3 removes both applicableModels and applicableModelsUpdatedAt."""
    fc = _FakeClients()
    fc.set_scan("events", [
        {"event_id": "maintenance.r1", "applicableModels": ["CMS-FLEET-MODEL"],
         "applicableModelsUpdatedAt": "2026-10-01T00:00:00Z"},
        {"event_id": "maintenance.r2", "applicableModels": ["MERIDIAN-WINDROSE"]},
        # Not touched — neither field
        {"event_id": "maintenance.r3"},
    ])
    result = retire_model.phase_p3(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert result["touched_count"] == 2
    calls = fc._tables[_mstg_tables()["events"]].update_item.call_args_list
    # E1 removes both; E2 removes only applicableModels
    first = calls[0].kwargs["UpdateExpression"]
    assert "applicableModels" in first
    second = calls[1].kwargs["UpdateExpression"]
    assert "applicableModels" in second
    # The event catalog's only key attribute is event_id (T10.2 live finding)
    assert [c.kwargs["Key"] for c in calls] == [{"event_id": "maintenance.r1"}, {"event_id": "maintenance.r2"}]


# ---------------------------------------------------------------------------
# P4 — model ACTIVE → RETIRED; refuses while a car names it (M10)
# ---------------------------------------------------------------------------


def test_phase_p4_moves_active_to_retired(tmp_path):
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3", version="1"),
    ])
    fc.set_scan("vehicles", [])
    result = retire_model.phase_p4(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert result["versions_retired"] == ["1"]
    call = fc._tables[_mstg_tables()["model"]].update_item.call_args
    assert call.kwargs["UpdateExpression"] == "SET #st = :new"
    assert call.kwargs["ConditionExpression"] == "#st = :old"
    assert call.kwargs["ExpressionAttributeValues"] == {":new": "RETIRED", ":old": "ACTIVE"}


def test_phase_p4_refuses_while_car_names_model(tmp_path):
    """M10: P4 refuses while a car still names the model being retired."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("CMS-FLEET-MODEL", "cms-fleet-v3")])
    fc.set_scan("vehicles", [
        _vehicle("V1", "CMS-FLEET-MODEL", dataSource="vehicle-telemetry", fuelType="gasoline"),
    ])
    with pytest.raises(retire_model.RetireError, match="still name"):
        retire_model.phase_p4(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)


# ---------------------------------------------------------------------------
# P5 — decoder records → RETIRED (model's ref + --also-retire)
# ---------------------------------------------------------------------------


def test_phase_p5_retires_metadata_records(tmp_path):
    """P5 marks the model's ref + --also-retire refs as RETIRED (metadata only)."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _active_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
    ])
    # The metadata record's key, as data_processing_api.py writes it (T10.2 live finding: sk is DECODER#<ref>, not
    # MANIFEST, which is the per-sync-ID snapshot).
    manifest_items = {
        ("DECODER#cms-fleet-v3#1", "DECODER#cms-fleet-v3"): {"status": "ACTIVE"},
        ("DECODER#cms-fleet-v4#1", "DECODER#cms-fleet-v4"): {"status": "ACTIVE"},
        ("DECODER#cms-fleet-v3#1", "MANIFEST"): {"status": "WRONG-RECORD"},
    }
    fc._tables[_mstg_tables()["decoder"]].get_item.side_effect = lambda Key, **_kw: {
        "Item": manifest_items.get((Key["pk"], Key["sk"]))
    }
    result = retire_model.phase_p5(
        fc.as_dict(), "CMS-FLEET-MODEL", ["cms-fleet-v4"],
        str(tmp_path), apply=True,
    )
    assert result["refs"] == ["cms-fleet-v3", "cms-fleet-v4"]
    assert result["write_count"] == 2
    for call in fc._tables[_mstg_tables()["decoder"]].update_item.call_args_list:
        # Each writes status=RETIRED conditionally on old=ACTIVE
        assert call.kwargs["UpdateExpression"] == "SET #st = :new"
        assert call.kwargs["ExpressionAttributeValues"][":new"] == "RETIRED"
        assert call.kwargs["ExpressionAttributeValues"][":old"] == "ACTIVE"
    keys = [c.kwargs["Key"] for c in fc._tables[_mstg_tables()["decoder"]].update_item.call_args_list]
    assert keys == [{"pk": "DECODER#cms-fleet-v3#1", "sk": "DECODER#cms-fleet-v3"},
                    {"pk": "DECODER#cms-fleet-v4#1", "sk": "DECODER#cms-fleet-v4"}]
    assert result["missing_metadata"] == []


def test_p5_metadata_key_matches_the_data_processing_api():
    """retire_model's metadata key is the one data_processing_api.py reads (get_item ... sk f'DECODER#{name}')."""
    import pathlib
    api = (pathlib.Path(__file__).resolve().parents[3] / "services" / "data_processing" / "lambda"
           / "data_processing_api.py").read_text()
    assert "Key={'pk': f'DECODER#{name}#1', 'sk': f'DECODER#{name}'}" in api
    assert retire_model.decoder_meta_key("x-v1") == {"pk": "DECODER#x-v1#1", "sk": "DECODER#x-v1"}


def test_phase_p5_absent_metadata_skipped(tmp_path):
    """A ref whose metadata record doesn't exist is skipped (harmless)."""
    fc = _FakeClients()
    fc.set_scan("model", [_active_model("CMS-FLEET-MODEL", "cms-fleet-v3")])
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": None}
    result = retire_model.phase_p5(
        fc.as_dict(), "CMS-FLEET-MODEL", [], str(tmp_path), apply=True,
    )
    assert result["write_count"] == 0
    assert result["missing_metadata"] == ["cms-fleet-v3"]


# ---------------------------------------------------------------------------
# P6 — pointer delete; refuses while ACTIVE model names base (M19)
# ---------------------------------------------------------------------------


def test_phase_p6_deletes_pointer(tmp_path):
    fc = _FakeClients()
    # CMS-FLEET-MODEL retired; only MISTRAL ACTIVE, names a different ref
    fc.set_scan("model", [
        _retired_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        _active_model("MERIDIAN-MISTRAL", "meridian-mistral-v1", powertrain="ICE_GASOLINE"),
    ])
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {
        "Item": {"pk": "DECODER#cms-fleet-v3#1", "sk": "CURRENT_BUILD",
                 "syncId": "cms-fleet-v3@abc", "s3Key": "snap.bin"},
    }
    result = retire_model.phase_p6(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert result["refs_deleted"] == ["cms-fleet-v3"]
    call = fc._tables[_mstg_tables()["decoder"]].delete_item.call_args
    assert call.kwargs["ConditionExpression"] == "syncId = :sid"
    assert call.kwargs["ExpressionAttributeValues"][":sid"] == "cms-fleet-v3@abc"


def test_phase_p6_refuses_while_active_model_names_base(tmp_path):
    """M19: an ACTIVE non-retired model naming the base refuses the P6 delete."""
    fc = _FakeClients()
    fc.set_scan("model", [
        _retired_model("CMS-FLEET-MODEL", "cms-fleet-v3"),
        # Some other model still points at cms-fleet-v3 for some reason
        _active_model("OTHER-ACTIVE", "cms-fleet-v3", powertrain="ICE_GASOLINE"),
    ])
    with pytest.raises(retire_model.RetireError, match="still names base"):
        retire_model.phase_p6(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)


def test_phase_p6_no_item_no_write(tmp_path):
    """If the pointer is already gone, P6 is a no-op write-wise."""
    fc = _FakeClients()
    fc.set_scan("model", [_retired_model("CMS-FLEET-MODEL", "cms-fleet-v3")])
    fc._tables[_mstg_tables()["decoder"]].get_item.return_value = {"Item": None}
    result = retire_model.phase_p6(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert result["write_count"] == 0
    assert result["refs_deleted"] == []  # item was None → nothing deleted


# ---------------------------------------------------------------------------
# T10.0 live finding (2026-12-12): --check list 6 read a log group that doesn't exist
# ---------------------------------------------------------------------------

def test_checkin_log_group_matches_the_stack():
    """The check-in log group retire_model reads is the one the fleetwise stack creates for the campaign-sync app."""
    import pathlib
    import retire_model as rm
    stack = (pathlib.Path(__file__).resolve().parents[2] / "stacks" / "fwe_telemetry_stack.py").read_text()
    template = 'log_group_name=f"/aws/kinesis-analytics/cms-{stage}-flink-campaign-sync-processor"'
    assert template in stack
    assert rm.checkin_log_group("staging") == "/aws/kinesis-analytics/cms-staging-flink-campaign-sync-processor"
    assert rm.checkin_log_group("prod") == "/aws/kinesis-analytics/cms-prod-flink-campaign-sync-processor"


def test_p2_p3_undo_restore_by_the_tables_real_keys(tmp_path):
    """--undo of P2 and P3 restores each row by its real key; an entry without a key is reported, never silently skipped."""
    import json as _json
    fc = _FakeClients()
    _fc_with_retired_model(fc)
    fc.set_scan("campaigns", [{"campaignId": "C1", "status": "RUNNING", "decoderManifestId": "cms-fleet-v3"}])
    fc.set_scan("events", [{"event_id": "maintenance.r1", "applicableModels": ["CMS-FLEET-MODEL"]}])
    p2 = retire_model.phase_p2(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    p3 = retire_model.phase_p3(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    for before, table, key in ((p2["before_image"], "campaigns", {"campaignId": "C1"}),
                               (p3["before_image"], "events", {"event_id": "maintenance.r1"})):
        payload = _json.load(open(before))
        t = fc._tables[_mstg_tables()[table]]
        t.update_item.reset_mock()
        res = {"restored": 0, "skipped": []}
        undo = retire_model._undo_p2 if table == "campaigns" else retire_model._undo_p3
        undo(fc.as_dict(), payload, True, res)
        assert res == {"restored": 1, "skipped": []}
        assert t.update_item.call_args.kwargs["Key"] == key
        res = {"restored": 0, "skipped": []}
        undo(fc.as_dict(), {"touched_before": [{"decoderManifestId": "cms-fleet-v3", "has_am": True,
                                                "applicableModels": ["X"]}]}, True, res)
        assert res["restored"] == 0 and len(res["skipped"]) == 1


def test_p2_refuses_a_row_without_its_key(tmp_path):
    fc = _FakeClients()
    _fc_with_retired_model(fc)
    fc.set_scan("campaigns", [{"pk": "C1", "status": "RUNNING", "decoderManifestId": "cms-fleet-v3"}])
    with pytest.raises(retire_model.RetireError):
        retire_model.phase_p2(fc.as_dict(), "CMS-FLEET-MODEL", str(tmp_path), apply=True)
    assert fc._tables[_mstg_tables()["campaigns"]].update_item.call_count == 0


# ---------------------------------------------------------------------------
# Review g10 (2026-12-12): pins to the owning code, CLI exit codes, undo reporting
# ---------------------------------------------------------------------------

_REPO = __import__("pathlib").Path(__file__).resolve().parents[3]


def test_p2_p3_key_attrs_match_the_stack():
    """P2/P3 key attributes are the partition keys data_processing_stack.py gives the two tables (no sort key)."""
    import re
    stack = (_REPO / "deployment" / "stacks" / "data_processing_stack.py").read_text()
    for table, attrs in (("campaigns", retire_model.CAMPAIGNS_KEY_ATTRS),
                         ("event-catalog", retire_model.EVENT_CATALOG_KEY_ATTRS)):
        m = re.search(r"table_name=f'cms-\{deployment_stage\}-" + re.escape(table) + r"',\s*partition_key="
                      r"dynamodb\.Attribute\(\s*name='([^']+)'(.{0,400}?)\)\s*,\s*billing_mode", stack, re.S)
        assert m, table
        assert (m.group(1),) == attrs, (table, m.group(1), attrs)
        nxt = stack[m.end():m.end() + 200]
        assert "sort_key" not in stack[m.start():m.end() + 1] and "sort_key" not in nxt.split("removal_policy")[0]


def test_status_checkin_attr_matches_the_sink():
    """--check list 6's status source filters on the attribute VehicleCampaignStatusSink writes."""
    java = (_REPO / "modules" / "flink" / "src" / "main" / "java" / "com" / "cms" / "telemetry"
            / "VehicleCampaignStatusSink.java").read_text()
    assert f'item.put("{retire_model.STATUS_CHECKIN_ATTR}", AttributeValue.fromN(' in java
    assert 'item.put("updatedAt"' not in java


def test_status_scan_filters_on_the_checkin_attr():
    t = MagicMock()
    t.scan.return_value = {"Items": []}
    retire_model.scan_recent_sync_status(t, 123)
    kw = t.scan.call_args.kwargs
    assert kw["ExpressionAttributeNames"] == {"#ut": "lastCheckinAt"}
    assert kw["ExpressionAttributeValues"] == {":s": 123}


def _cli(monkeypatch, tmp_path):
    import readonly_guard
    monkeypatch.setattr(readonly_guard, "install_process_guard", lambda: None)
    monkeypatch.setattr(readonly_guard, "install_allowlist_guard", lambda *_a, **_k: None)
    monkeypatch.setattr(retire_model, "_build_clients", lambda *_a, **_k: {})


def test_cli_p5_exits_2_when_a_metadata_record_is_missing(monkeypatch, tmp_path):
    _cli(monkeypatch, tmp_path)
    out = {"model": "M", "refs": ["r"], "missing_metadata": ["r"], "write_count": 0, "before_image": "x"}
    monkeypatch.setattr(retire_model, "phase_p5", lambda *_a, **_k: out)
    argv = ["--stage", "t", "--region", "us-west-2", "--model", "M", "--out-dir", str(tmp_path), "--phase", "P5"]
    assert retire_model.main(argv) == 2
    out["missing_metadata"] = []
    assert retire_model.main(argv) == 0


def test_cli_undo_exits_2_when_entries_were_skipped(monkeypatch, tmp_path):
    _cli(monkeypatch, tmp_path)
    res = {"phase": "P4", "restored": 0, "skipped": [{"error": "x"}], "reads_only": False}
    monkeypatch.setattr(retire_model, "undo_from_before_image", lambda *_a, **_k: res)
    argv = ["--stage", "t", "--region", "us-west-2", "--undo", "b.json", "--apply"]
    assert retire_model.main(argv) == 2
    res["skipped"] = []
    assert retire_model.main(argv) == 0


def test_undo_reports_malformed_entries_for_p1_p4_p5():
    res = {"restored": 0, "skipped": []}
    retire_model._undo_p1({}, {"moved_before": [{"modelManifestName": "X"}],
                               "stale_ref_fixes_before": [{"decoderManifestRef": "r"}]}, True, res)
    retire_model._undo_p4({}, {"touched_before": [{"pk": "MODEL#X#1"}]}, True, res)
    retire_model._undo_p5({}, {"touched_before": [{"present": True}]}, True, res)
    assert [e["phase"] for e in res["skipped"]] == ["P1/moved", "P1/stale-ref", "P4", "P5"]
    assert res["restored"] == 0
