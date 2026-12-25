"""RED tests for vehicle_record.py (task 8.1).

All tests here will fail at collection time with ImportError until
services/fleet_intelligence/vehicle_record.py exists — that is the
desired red state.

Contract: .kiro/specs/2026-10-22-vehicle-data-consistency/g8/design.md
§§ "The record contract", "Module interface".
"""
from __future__ import annotations

import importlib
import json
import os
import re
import sys
from decimal import Decimal

import pytest

# ---------------------------------------------------------------------------
# Module under test — deliberately un-guarded; ImportError == red state
# ---------------------------------------------------------------------------
from services.fleet_intelligence.vehicle_record import (   # noqa: E402
    build_record,
    derive_source_line,
    list_page,
)
from services.fleet_intelligence import maker              # FORBIDDEN_TOKENS, BadRequest

# ---------------------------------------------------------------------------
# Key-set contracts (design.md § "The record contract")
# ---------------------------------------------------------------------------
_TOP_LEVEL = {"vin", "identity", "values", "snapshot", "snapshotStatus",
              "faultCodes", "findings", "recalls", "dataCollection", "sourceLine"}

_IDENTITY_KEYS = {"make", "model", "modelYear", "bodyType", "powertrain",
                  "inServiceDate", "batteryCapacityKwh", "fleetType", "connectionType"}

_VALUES_KEYS = {"odometer", "batteryCharge", "batteryHealth", "batteryAge",
                "tires", "faults"}  # no service — W3: main_api adds alert count FI can't read
_SCALAR_KEYS = {"value", "asOf", "basis"}

_SNAPSHOT_KEYS = {"runDate", "dataThrough", "computedAt"}

_FAULT_CODES_KEYS = {"status", "data", "dataAsOf"}
_FAULT_ROW_KEYS = {
    "code", "firstSeen", "lastSeen", "occurrences", "severityBand",
    "system", "componentId", "status", "repairedOn",
}
_FINDINGS_KEYS = {"status", "data"}
_FINDING_ROW_KEYS = {"kind", "severity", "headline", "computedAt", "expiresAt"}

_RECALLS_KEYS = {"status", "computedAt", "data"}
_RECALL_ROW_KEYS = {
    "campaignId", "recallClass", "doNotDrive", "parkOutside", "safetyText",
    "component", "remedyAvailableFrom", "receivedDate", "matchBasis",
    "confirmingCode", "confirmingSeenOn", "remedied", "remediedOn",
}
_DC_KEYS = {"covered", "campaigns"}
_DC_CAMP_KEYS = {"campaignId", "campaignName", "target", "signalCount", "createdAt"}
_SOURCE_LINE_KEYS = {"kind", "device", "lastReceivedAt"}

_NOW_MS = 1_700_000_000_000  # fixed epoch ms for determinism

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------
_VIN = "MRDTEST0000000001"   # 17 chars, no I/O/Q
_VID = "VEH-TEST-001"
_REG_FLEET_ID = "flt-test-reg-001"   # registry fleet id — must never appear in output


def _vehicle_row(**extra):
    """Base onboard vehicle row.  Identity comes from the resolved attribute view (D12): make/model/year and
    inServiceDate from the row, body/powertrain/battery from the model row (_model_row).  startingFacts is a
    legacy simulator baseline the view ignores; it is kept here, with different values, to prove that.
    **extra injects overrides or forbidden fields."""
    return {
        "vehicleId": _VID,                  # must NOT appear in output
        "vin": _VIN,
        "fleetId": _REG_FLEET_ID,           # must NOT appear in output
        "dataSource": "vehicle-telemetry",
        "make": "Meridian",
        "model": "Electra-5",
        "year": 2024,
        "inServiceDate": "2024-03-01",
        "modelManifestName": "ELECTRA-5",
        "modelManifestVersion": "2",
        "startingFacts": {
            "make": "Meridian",
            "model": "Electra-5",
            "modelYear": 2024,
            "bodyType": "SUV",
            "powertrain": "BEV",
            "inServiceDate": "2024-03-01",
            "batteryCapacityKwh": Decimal("75.0"),
        },
        **extra,
    }


def _model_row(**extra):
    """The car's model row (cms-<stage>-model-manifest), joined on name and version."""
    return {
        "pk": "MODEL#ELECTRA-5#2", "sk": "MODEL#ELECTRA-5",
        "modelManifestName": "ELECTRA-5", "modelManifestVersion": "2",
        "bodyType": "suv", "powertrain": "EV", "batteryCapacityKwh": Decimal("77.4"),
        **extra,
    }


def _snapshot_item():
    """Snapshot shaped as job._build_snapshot_item writes it: basis='history',
    real nested tires/service/faults blocks used by the agreement tests."""
    return {
        "vehicleId": _VID,
        "runDate": "2024-06-01",
        "dataThrough": "2024-05-31",
        "computedAt": "2024-06-01T03:00:00+00:00",
        "odometer": {"value": Decimal("12345.0"), "asOf": "2024-05-31", "basis": "history"},
        "batteryCharge": {"value": Decimal("82.5"), "asOf": "2024-05-31", "basis": "history"},
        "batteryHealth": {"value": Decimal("94.0"), "asOf": "2024-05-31", "basis": "history"},
        "batteryAge": {"value": Decimal("365"), "asOf": "2024-05-31", "basis": "history"},
        "tires": {
            "asOf": "2024-05-31", "basis": "history",
            "positions": {
                "FL": {
                    "treadDepthMm": Decimal("7.5"), "pressurePsi": Decimal("35.0"),
                    "wearCategory": "good", "needsReplacement": False,
                    "asOf": "2024-05-31",
                },
            },
        },
        "service": {
            "open": 2, "openAsOf": "2024-05-31",
            "completed": 5, "completedAsOf": "2024-05-30",
            "basis": "history",
        },
        "faults": {"open": 1, "history": 3, "asOf": "2024-05-20", "basis": "history"},
    }


def _fault_rows():
    return [{
        "code": "P0AB6", "firstSeen": "2024-01-01", "lastSeen": "2024-05-20",
        "occurrences": 3, "severityBand": "p0", "system": "battery",
        "componentId": "bat-001", "status": "open", "repairedOn": None,
        "repairRef": "RO-999",        # must be stripped
        "fleet_id": _REG_FLEET_ID,    # must be stripped
        "vehicle_id": _VID,           # must be stripped
    }]


def _finding_rows():
    return [{
        "kind": "battery", "severity": "p0",
        "headline": "Battery health degraded",
        "computedAt": "2024-06-01T00:00:00+00:00",
        "expiresAt": "2024-12-01T00:00:00+00:00",
        "evidence": [{"source": "athena"}],    # must be stripped
        "vehicleId": _VID,                     # must be stripped
        "fleet_id": _REG_FLEET_ID,             # must be stripped
    }]


def _recall_result_ok():
    return {
        "available": True, "source_read": True,
        "computed_at": "2024-06-01T00:00:00+00:00",
        "vin": _VIN,
        "campaigns": [{
            "campaign_id": "MRD-2024-001", "recall_class": "safety",
            "do_not_drive": True, "park_outside": False,
            "safety_text": "Do not drive.", "component": "Battery module",
            "remedy_available_from": "2024-05-01", "received_date": "2024-04-01",
            "match_basis": "CONFIRMED", "confirming_code": "P0AB6",
            "confirming_seen_on": "2024-03-15",
            "remedied": False, "remedied_on": None,
            "vin": _VIN,                 # source row field — must be stripped
            "vehicle_id": _VID,          # must be stripped
            "fleet_id": _REG_FLEET_ID,   # must be stripped
        }],
    }


def _campaigns_onboard():
    return [
        {"campaignId": "camp-001", "campaignName": "Tire Monitor",
         "status": "RUNNING", "targetArn": f"fleet:{_REG_FLEET_ID}",
         "signalsToCollect": ["s1", "s2"],
         "createdAt": "2024-01-01T00:00:00+00:00"},
        {"campaignId": "camp-tpl", "campaignName": "template campaign",
         "status": "RUNNING", "targetArn": "template",  # must be excluded
         "signalsToCollect": ["s3"],
         "createdAt": "2024-01-02T00:00:00+00:00"},
    ]


def _base_kwargs(**override):
    """Full valid build_record kwargs; **override replaces specific fields."""
    # Use {**base, **override} so override keys replace defaults without the
    # Python 3 TypeError that dict(a=1, **{'a': 2}) raises on duplicate keys.
    base = dict(
        vin=_VIN,
        vehicle_row=_vehicle_row(),
        model_row=_model_row(),
        fleet_type="rental",
        snapshot_item=_snapshot_item(),
        snapshot_status="ok",
        fault_rows=_fault_rows(),
        fault_data_as_of="2024-06-01T00:00:00+00:00",
        finding_rows=_finding_rows(),
        recall_result=_recall_result_ok(),
        campaigns=_campaigns_onboard(),
        live_tier={"onRoster": True, "mode": "mqtt_direct"},
        latest_message={"timestamp": _NOW_MS - 5 * 60 * 1000, "source": "mqtt_direct"},
        now_ms=_NOW_MS,
    )
    return {**base, **override}

# ---------------------------------------------------------------------------
# Build-record: key-set contract
# ---------------------------------------------------------------------------
class TestBuildRecordContract:

    def _rec(self):
        return build_record(**_base_kwargs())

    def test_top_level_keys(self):
        assert set(self._rec()) == _TOP_LEVEL

    def test_identity_keys(self):
        assert set(self._rec()["identity"]) == _IDENTITY_KEYS

    def test_values_keys(self):
        assert set(self._rec()["values"]) == _VALUES_KEYS

    def test_scalar_odometer_keys(self):
        assert set(self._rec()["values"]["odometer"]) == _SCALAR_KEYS

    def test_scalar_battery_charge_keys(self):
        assert set(self._rec()["values"]["batteryCharge"]) == _SCALAR_KEYS

    def test_scalar_battery_health_keys(self):
        assert set(self._rec()["values"]["batteryHealth"]) == _SCALAR_KEYS

    def test_scalar_battery_age_keys(self):
        assert set(self._rec()["values"]["batteryAge"]) == _SCALAR_KEYS

    def test_snapshot_block_keys(self):
        assert set(self._rec()["snapshot"]) == _SNAPSHOT_KEYS

    def test_fault_codes_block_keys(self):
        assert set(self._rec()["faultCodes"]) == _FAULT_CODES_KEYS

    def test_fault_codes_row_keys(self):
        assert set(self._rec()["faultCodes"]["data"][0]) == _FAULT_ROW_KEYS

    def test_findings_block_keys(self):
        assert set(self._rec()["findings"]) == _FINDINGS_KEYS

    def test_findings_row_keys(self):
        assert set(self._rec()["findings"]["data"][0]) == _FINDING_ROW_KEYS

    def test_recalls_block_keys(self):
        assert set(self._rec()["recalls"]) == _RECALLS_KEYS

    def test_recalls_row_keys(self):
        assert set(self._rec()["recalls"]["data"][0]) == _RECALL_ROW_KEYS

    def test_data_collection_block_keys(self):
        assert set(self._rec()["dataCollection"]) == _DC_KEYS

    def test_data_collection_campaign_row_keys(self):
        camp = next(
            c for c in self._rec()["dataCollection"]["campaigns"]
            if c["campaignId"] == "camp-001"
        )
        assert set(camp) == _DC_CAMP_KEYS

    def test_source_line_keys(self):
        assert set(self._rec()["sourceLine"]) == _SOURCE_LINE_KEYS


# ---------------------------------------------------------------------------
# Forbidden-token scan
# ---------------------------------------------------------------------------
def _assert_no_forbidden(rec: dict) -> None:
    blob = json.dumps(rec)
    assert not maker._FORBIDDEN_TOKEN_RE.search(blob), \
        "forbidden token key leaked into output"
    assert not maker._FLEET_ID_RE.search(blob), "fleet-id shape leaked into output"


class TestForbiddenTokens:

    def test_positive_control_all_forbidden_keys_in_vehicle_row(self):
        """Row carries every forbidden key; none must appear in the output."""
        dirty = _vehicle_row(
            fleetId="flt-test-reg-001", fleetName="Test Fleet",
            driverId="DRV-001", lat=37.77, lng=-122.4,
            tripId="TRIP-001", cost_usd=100.0, totalCost=200.0,
            repairRef="RO-forbidden", evidence=[{"x": "y"}],
            vehicleId=_VID,
        )
        _assert_no_forbidden(build_record(**_base_kwargs(vehicle_row=dirty)))

    def test_fleet_id_re_fires_on_planted_value(self):
        """Prove maker._FLEET_ID_RE catches a leaked value."""
        assert maker._FLEET_ID_RE.search(json.dumps({"x": "flt-test-reg-001"}))

    def test_forbidden_token_re_detectable(self):
        """Prove maker._FORBIDDEN_TOKEN_RE fires when a token is present."""
        assert maker._FORBIDDEN_TOKEN_RE.search(json.dumps({"fleetId": "x"}))

    def test_finding_headline_with_fleet_id_reads_null(self):
        """safe_text on a headline embedding a fleet id shape → null."""
        rows = [{"kind": "battery", "severity": "p0",
                 "headline": f"Issue for {_REG_FLEET_ID}",
                 "computedAt": "2024-06-01T00:00:00+00:00",
                 "expiresAt": "2024-12-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(finding_rows=rows))
        assert rec["findings"]["data"][0]["headline"] is None

    def test_recall_safety_text_with_fleet_id_reads_null(self):
        """safe_text on safetyText embedding a fleet id shape → null."""
        r = _recall_result_ok()
        r["campaigns"][0]["safety_text"] = f"Contact {_REG_FLEET_ID} only."
        rec = build_record(**_base_kwargs(recall_result=r))
        assert rec["recalls"]["data"][0]["safetyText"] is None

    def test_campaign_id_with_fleet_id_shape_reads_null(self):
        """_code on a campaignId matching _FLEET_ID_RE → null."""
        cams = [{"campaignId": "FLEET-X001", "campaignName": "BadId",
                 "status": "RUNNING", "targetArn": f"vehicle:{_VIN}",
                 "signalsToCollect": ["s"], "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["campaigns"][0]["campaignId"] is None

    def test_positive_control_all_read_fields_dirty_build_record(self):
        """Fleet-id shapes in every string field build_record reads must not
        appear in json.dumps(output).  Catches R3-class mutations where _code
        is removed from a read field (review 8.1 cycles 1-2: every recall string
        and every tire-position string included)."""
        _F = "flt-c1-test"
        dirty_snap = {
            "vehicleId": _VID,
            "runDate": _F, "dataThrough": _F, "computedAt": _F,
            "odometer":      {"value": Decimal("1"),   "asOf": _F, "basis": _F},
            "batteryCharge": {"value": Decimal("50"),  "asOf": _F, "basis": _F},
            "batteryHealth": {"value": Decimal("90"),  "asOf": _F, "basis": _F},
            "batteryAge":    {"value": Decimal("100"), "asOf": _F, "basis": _F},
            "tires": {"asOf": _F, "basis": _F, "positions": {
                "FL": {"treadDepthMm": Decimal("7"), "pressurePsi": Decimal("35"),
                       "wearCategory": _F, "needsReplacement": False,
                       "asOf": _F},
            }},
            "faults": {"open": 1, "history": 2, "asOf": _F, "basis": _F},
        }
        dirty_faults = [{"code": _F, "firstSeen": _F, "lastSeen": _F,
                         "occurrences": 1, "severityBand": _F, "system": _F,
                         "componentId": _F, "status": _F, "repairedOn": _F}]
        dirty_findings = [{"kind": _F, "severity": _F, "headline": _F,
                           "computedAt": _F, "expiresAt": _F}]
        dirty_r = _recall_result_ok()
        dirty_r["computed_at"] = _F
        for k in ("safety_text", "campaign_id", "recall_class", "component",
                  "remedy_available_from", "received_date", "match_basis",
                  "confirming_code", "confirming_seen_on", "remedied_on"):
            dirty_r["campaigns"][0][k] = _F
        dirty_cams = [{"campaignId": "FLEET-X001", "campaignName": _F,
                       "status": "RUNNING", "targetArn": f"vehicle:{_VIN}",
                       "signalsToCollect": ["s"], "createdAt": _F}]
        row = _vehicle_row(make=_F, model=_F)
        rec = build_record(**_base_kwargs(
            vehicle_row=row, model_row=_model_row(bodyType=_F, powertrain=_F), snapshot_item=dirty_snap, snapshot_status="ok",
            fault_rows=dirty_faults, fault_data_as_of=_F, finding_rows=dirty_findings,
            recall_result=dirty_r, campaigns=dirty_cams,
        ))
        _assert_no_forbidden(rec)

    def test_positive_control_list_page_dirty_rows_clean_output(self):
        """Fleet-id shapes in list-row string fields must be nulled by _code."""
        _F = "flt-c1-test"
        dirty_rows = [{"vin": "MRDTEST0000000001", "fleetId": "flt-a",
                       "make": _F, "model": _F, "year": 2024,
                       "dataSource": "vehicle-telemetry"}]
        result = list_page(dirty_rows, {"flt-a": "rental"}, {})
        _assert_no_forbidden(result)


# ---------------------------------------------------------------------------
# Tires + faults projection (W2)
# ---------------------------------------------------------------------------
_TIRE_POS_KEYS = frozenset({"treadDepthMm", "pressurePsi", "wearCategory",
                             "needsReplacement", "asOf"})
_TIRES_TOP_KEYS = frozenset({"asOf", "basis", "positions"})
_FAULTS_KEYS = frozenset({"open", "history", "asOf", "basis"})


def _dirty_snap_extra_key():
    """Snapshot whose FL position has an extra key that must be stripped."""
    snap = _snapshot_item()
    snap["tires"]["positions"]["FL"]["extraField"] = "should-be-gone"
    return snap


def _dirty_snap_fleet_id_position_name():
    """Snapshot whose position name is a fleet-id shape (must be nulled/dropped)."""
    snap = _snapshot_item()
    snap["tires"]["positions"]["flt-w2-pos"] = dict(
        snap["tires"]["positions"]["FL"])
    return snap


class TestTiresProjection:

    def test_position_key_set_exact_no_extras(self):
        """Extra keys in a position dict must be stripped to exact 5-key set."""
        rec = build_record(**_base_kwargs(
            snapshot_item=_dirty_snap_extra_key(), snapshot_status="ok"))
        for pos, data in rec["values"]["tires"]["positions"].items():
            assert set(data) == _TIRE_POS_KEYS, f"position {pos}: {set(data)}"

    def test_position_name_with_fleet_id_shape_dropped(self):
        """A position name matching _FLEET_ID_RE must be dropped from output."""
        rec = build_record(**_base_kwargs(
            snapshot_item=_dirty_snap_fleet_id_position_name(),
            snapshot_status="ok"))
        positions = rec["values"]["tires"]["positions"]
        assert "flt-w2-pos" not in positions
        _assert_no_forbidden(rec)

    def test_tires_top_level_key_set(self):
        assert set(build_record(**_base_kwargs())["values"]["tires"]) == _TIRES_TOP_KEYS

    def test_faults_key_set_exact(self):
        faults = build_record(**_base_kwargs())["values"]["faults"]
        assert set(faults) == _FAULTS_KEYS

# ---------------------------------------------------------------------------
# Snapshot-status null blocks
# ---------------------------------------------------------------------------
class TestSnapshotStatus:
    _NULL_SCALAR: dict = {"value": None, "asOf": None, "basis": None}

    def test_none_status_gives_null_scalars(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="none"))
        for key in ("odometer", "batteryCharge", "batteryHealth", "batteryAge"):
            assert rec["values"][key] == self._NULL_SCALAR, key

    def test_none_status_gives_null_complex_values(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="none"))
        for key in ("tires", "faults"):  # service dropped (W3)
            assert rec["values"][key] is None, key

    def test_error_status_gives_null_scalars(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="error"))
        for key in ("odometer", "batteryCharge", "batteryHealth", "batteryAge"):
            assert rec["values"][key] == self._NULL_SCALAR, key

    def test_error_status_gives_null_complex_values(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="error"))
        for key in ("tires", "faults"):  # service dropped (W3)
            assert rec["values"][key] is None, key

    def test_none_status_snapshot_block_null(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="none"))
        assert rec["snapshot"] is None
        assert rec["snapshotStatus"] == "none"

    def test_error_status_snapshot_block_null(self):
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="error"))
        assert rec["snapshot"] is None
        assert rec["snapshotStatus"] == "error"

    def test_ok_status_snapshot_block_present(self):
        rec = build_record(**_base_kwargs())
        assert rec["snapshot"] is not None
        assert rec["snapshotStatus"] == "ok"


# ---------------------------------------------------------------------------
# Identity block
# ---------------------------------------------------------------------------
class TestIdentity:

    def test_valid_fleet_types_accepted(self):
        for ft in ("rental", "delivery", "field", "field_service", "public", "city"):
            rec = build_record(**_base_kwargs(fleet_type=ft))
            assert rec["identity"]["fleetType"] == ft, ft

    def test_invalid_fleet_type_becomes_null(self):
        rec = build_record(**_base_kwargs(fleet_type="unknown_type"))
        assert rec["identity"]["fleetType"] is None

    def test_none_fleet_type_becomes_null(self):
        rec = build_record(**_base_kwargs(fleet_type=None))
        assert rec["identity"]["fleetType"] is None

    def test_connection_type_onboard_for_vehicle_telemetry(self):
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(dataSource="vehicle-telemetry")))
        assert rec["identity"]["connectionType"] == "onboard"

    def test_connection_type_cloud_for_cloud_telemetry(self):
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(dataSource="cloud-telemetry")))
        assert rec["identity"]["connectionType"] == "cloud"

    def test_connection_type_cloud_for_cloud_oem1(self):
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(dataSource="cloud-oem1")))
        assert rec["identity"]["connectionType"] == "cloud"

    def test_connection_type_null_for_unknown_source(self):
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(dataSource="unknown-source")))
        assert rec["identity"]["connectionType"] is None

    def test_identity_reads_view_not_starting_facts(self):
        """D12: make/model/year/inServiceDate from the row, body/powertrain/battery from the model row;
        startingFacts (different values) is never read."""
        row = _vehicle_row()
        row["startingFacts"] = {"make": "SfMake", "model": "SfModel", "modelYear": 1999, "bodyType": "SUV",
                                "powertrain": "electric", "inServiceDate": "1999-01-01",
                                "batteryCapacityKwh": Decimal("10")}
        ident = build_record(**_base_kwargs(vehicle_row=row, groups="platform-admin"))["identity"]
        assert ident["make"] == "Meridian"
        assert ident["model"] == "Electra-5"
        assert ident["modelYear"] == 2024
        assert ident["inServiceDate"] == "2024-03-01"
        assert ident["bodyType"] == "suv"
        assert ident["powertrain"] == "Electric"
        assert ident["batteryCapacityKwh"] == 77.4

    @pytest.mark.parametrize("enum, label", [
        ("EV", "Electric"), ("HYBRID", "Hybrid"), ("ICE_GASOLINE", "Gasoline"), ("ICE_DIESEL", "Diesel"),
    ])
    def test_powertrain_label_map(self, enum, label):
        model = _model_row(powertrain=enum)
        if enum.startswith("ICE"):
            del model["batteryCapacityKwh"]
        assert build_record(**_base_kwargs(model_row=model))["identity"]["powertrain"] == label

    def test_powertrain_outside_enum_is_null(self):
        rec = build_record(**_base_kwargs(model_row=_model_row(powertrain="BEV")))
        assert rec["identity"]["powertrain"] is None

    def test_trim_battery_overrides_model_battery(self):
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(trim="Long Range"),
            model_row=_model_row(trims={"Long Range": {"batteryCapacityKwh": Decimal("82")}})))
        assert rec["identity"]["batteryCapacityKwh"] == 82

    def test_no_model_row_model_attributes_null(self):
        """Car with no model row (or a failed read): model attributes are null; row identity still shows."""
        rec = build_record(**_base_kwargs(model_row=None))
        ident = rec["identity"]
        assert ident["make"] == "Meridian" and ident["modelYear"] == 2024
        assert ident["bodyType"] is None
        assert ident["powertrain"] is None
        assert ident["batteryCapacityKwh"] is None

    def test_legacy_string_year_and_missing_in_service_date(self):
        row = _vehicle_row(year="2023")
        del row["inServiceDate"]
        ident = build_record(**_base_kwargs(vehicle_row=row, groups="platform-admin"))["identity"]
        assert ident["modelYear"] == 2023
        assert ident["inServiceDate"] is None

    @pytest.mark.parametrize("groups", ["connected-services", "product-engineer", ["connected-services"], "", None])
    def test_in_service_date_is_null_outside_platform_admin(self, groups):
        """Question 10: inServiceDate (catalogue personal == about-owner) goes to platform-admin only."""
        ident = build_record(**_base_kwargs(groups=groups))["identity"]
        assert ident["inServiceDate"] is None
        assert ident["make"] == "Meridian" and ident["bodyType"] == "suv"

    @pytest.mark.parametrize("groups", ["platform-admin", ["connected-services", "platform-admin"],
                                        "connected-services,platform-admin", "[platform-admin]"])
    def test_in_service_date_is_returned_to_platform_admin(self, groups):
        assert build_record(**_base_kwargs(groups=groups))["identity"]["inServiceDate"] == "2024-03-01"


class TestReadModelRow:
    """read_model_row joins on modelManifestName AND modelManifestVersion."""

    class _Table:
        def __init__(self, items):
            self.items, self.keys = items, []

        def get_item(self, Key, **_kw):
            self.keys.append(Key)
            item = self.items.get((Key["pk"], Key["sk"]))
            return {"Item": item} if item else {}

    def _patch(self, monkeypatch, table):
        from services.fleet_intelligence import vehicle_record as vr
        monkeypatch.setenv("MODEL_MANIFEST_TABLE_NAME", "cms-test-model-manifest")
        monkeypatch.setattr(vr, "_ix", lambda: type("Ix", (), {"_table": staticmethod(lambda _tn: table)}))
        return vr

    def test_reads_the_cars_version(self, monkeypatch):
        v1, v2 = _model_row(modelManifestVersion="1", bodyType="sedan"), _model_row()
        table = self._Table({("MODEL#ELECTRA-5#1", "MODEL#ELECTRA-5"): v1, ("MODEL#ELECTRA-5#2", "MODEL#ELECTRA-5"): v2})
        vr = self._patch(monkeypatch, table)
        assert vr.read_model_row(_vehicle_row())["bodyType"] == "suv"
        assert table.keys == [{"pk": "MODEL#ELECTRA-5#2", "sk": "MODEL#ELECTRA-5"}]
        assert vr.read_model_row(_vehicle_row(modelManifestVersion=Decimal("1")))["bodyType"] == "sedan"

    def test_no_name_or_version_reads_nothing(self, monkeypatch):
        table = self._Table({})
        vr = self._patch(monkeypatch, table)
        row = _vehicle_row()
        del row["modelManifestVersion"]
        assert vr.read_model_row(row) is None
        assert vr.read_model_row(_vehicle_row(modelManifestName="")) is None
        assert table.keys == []

    def test_read_failure_is_none(self, monkeypatch):
        class _Boom:
            def get_item(self, **_kw):
                raise RuntimeError("ddb down")
        vr = self._patch(monkeypatch, _Boom())
        assert vr.read_model_row(_vehicle_row()) is None

    def test_read_failure_logs_the_error_class_not_its_message(self, monkeypatch, caplog):
        """An AccessDenied on the model-row grant must be told apart from "model not recorded"."""
        class AccessDeniedException(Exception):
            pass

        class _Denied:
            def get_item(self, **_kw):
                raise AccessDeniedException("arn:aws:iam::123456789012:role/secret-detail")
        vr = self._patch(monkeypatch, _Denied())
        with caplog.at_level("WARNING", logger=vr._LOG.name):
            assert vr.read_model_row(_vehicle_row()) is None
        assert "AccessDeniedException" in caplog.text
        assert "secret-detail" not in caplog.text

    def test_no_table_configured_is_none(self, monkeypatch):
        vr = self._patch(monkeypatch, self._Table({}))
        monkeypatch.delenv("MODEL_MANIFEST_TABLE_NAME")
        assert vr.read_model_row(_vehicle_row()) is None


# ---------------------------------------------------------------------------
# FaultCodes block
# ---------------------------------------------------------------------------
class TestFaultCodes:

    def test_ok_status_with_rows(self):
        assert build_record(**_base_kwargs())["faultCodes"]["status"] == "ok"

    def test_ok_status_with_empty_rows(self):
        rec = build_record(**_base_kwargs(fault_rows=[], fault_data_as_of=None))
        assert rec["faultCodes"]["status"] == "ok"
        assert rec["faultCodes"]["data"] == []

    def test_unavailable_when_fault_rows_is_none(self):
        rec = build_record(**_base_kwargs(fault_rows=None, fault_data_as_of=None))
        assert rec["faultCodes"]["status"] == "unavailable"

    def test_fault_row_strips_repair_ref(self):
        row = build_record(**_base_kwargs())["faultCodes"]["data"][0]
        assert "repairRef" not in row

    def test_fault_row_strips_fleet_id(self):
        row = build_record(**_base_kwargs())["faultCodes"]["data"][0]
        assert "fleet_id" not in row and "fleetId" not in row

    def test_fault_row_strips_vehicle_id(self):
        row = build_record(**_base_kwargs())["faultCodes"]["data"][0]
        assert "vehicle_id" not in row and "vehicleId" not in row


# ---------------------------------------------------------------------------
# Findings block
# ---------------------------------------------------------------------------
class TestFindings:

    def test_ok_status_with_rows(self):
        assert build_record(**_base_kwargs())["findings"]["status"] == "ok"

    def test_ok_status_with_empty_rows(self):
        rec = build_record(**_base_kwargs(finding_rows=[]))
        assert rec["findings"]["status"] == "ok"
        assert rec["findings"]["data"] == []

    def test_unavailable_when_finding_rows_is_none(self):
        rec = build_record(**_base_kwargs(finding_rows=None))
        assert rec["findings"]["status"] == "unavailable"

    def test_finding_row_strips_evidence(self):
        row = build_record(**_base_kwargs())["findings"]["data"][0]
        assert "evidence" not in row

    def test_finding_row_strips_vehicle_id(self):
        row = build_record(**_base_kwargs())["findings"]["data"][0]
        assert "vehicleId" not in row and "vehicle_id" not in row

    def test_finding_row_strips_fleet_id(self):
        row = build_record(**_base_kwargs())["findings"]["data"][0]
        assert "fleet_id" not in row and "fleetId" not in row


# ---------------------------------------------------------------------------
# Recalls block
# ---------------------------------------------------------------------------
class TestRecalls:

    def test_ok_status(self):
        assert build_record(**_base_kwargs())["recalls"]["status"] == "ok"

    def test_unavailable_when_not_available(self):
        rec = build_record(**_base_kwargs(recall_result={"available": False}))
        assert rec["recalls"]["status"] == "unavailable"

    def test_not_in_cohort_status(self):
        rec = build_record(**_base_kwargs(
            recall_result={"available": False, "reason": "not_in_cohort"}))
        assert rec["recalls"]["status"] == "not_in_cohort"

    def test_recall_row_strips_vin(self):
        row = build_record(**_base_kwargs())["recalls"]["data"][0]
        assert "vin" not in row

    def test_recall_row_strips_vehicle_id(self):
        row = build_record(**_base_kwargs())["recalls"]["data"][0]
        assert "vehicle_id" not in row and "vehicleId" not in row

    def test_recall_row_strips_fleet_id(self):
        row = build_record(**_base_kwargs())["recalls"]["data"][0]
        assert "fleet_id" not in row and "fleetId" not in row

# ---------------------------------------------------------------------------
# DataCollection block
# ---------------------------------------------------------------------------
class TestDataCollection:

    def test_template_target_campaign_excluded(self):
        """targetArn == 'template' must be excluded."""
        ids = [c["campaignId"] for c in
               build_record(**_base_kwargs())["dataCollection"]["campaigns"]]
        assert "camp-tpl" not in ids

    def test_non_template_campaign_included(self):
        ids = [c["campaignId"] for c in
               build_record(**_base_kwargs())["dataCollection"]["campaigns"]]
        assert "camp-001" in ids

    def test_fleet_target_arn_maps_to_fleet(self):
        camp = next(
            c for c in build_record(**_base_kwargs())["dataCollection"]["campaigns"]
            if c["campaignId"] == "camp-001"
        )
        assert camp["target"] == "fleet"

    def test_vehicle_target_arn_maps_to_vehicle(self):
        cams = [{"campaignId": "cv", "campaignName": "V",
                 "status": "RUNNING", "targetArn": f"vehicle:{_VIN}",
                 "signalsToCollect": ["s"], "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["campaigns"][0]["target"] == "vehicle"

    def test_all_target_arn_maps_to_all(self):
        cams = [{"campaignId": "ca", "campaignName": "A",
                 "status": "RUNNING", "targetArn": "all",
                 "signalsToCollect": ["s"], "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["campaigns"][0]["target"] == "all"

    def test_campaign_name_naming_fleet_id_becomes_null(self):
        """safe_text suppresses a name that embeds a fleet-id shape."""
        cams = [{"campaignId": "cn", "campaignName": "Campaign for flt-test-reg-001",
                 "status": "RUNNING", "targetArn": f"vehicle:{_VIN}",
                 "signalsToCollect": ["s"], "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["campaigns"][0]["campaignName"] is None

    def test_cloud_car_data_collection(self):
        """Cloud car → covered=null, campaigns=[] regardless of input campaigns."""
        rec = build_record(**_base_kwargs(
            vehicle_row=_vehicle_row(dataSource="cloud-telemetry"),
            campaigns=_campaigns_onboard(),
        ))
        assert rec["dataCollection"]["covered"] is None
        assert rec["dataCollection"]["campaigns"] == []

    def test_failed_campaigns_read(self):
        """campaigns=None (failed read) → {covered: null, campaigns: null}."""
        rec = build_record(**_base_kwargs(campaigns=None))
        assert rec["dataCollection"]["covered"] is None
        assert rec["dataCollection"]["campaigns"] is None

    def test_covered_true_when_running_campaign_with_signals(self):
        rec = build_record(**_base_kwargs())
        assert rec["dataCollection"]["covered"] is True

    def test_covered_false_when_running_campaign_has_empty_signals(self):
        """RUNNING campaign with empty signalsToCollect → covered=False."""
        cams = [{"campaignId": "camp-e", "campaignName": "Empty",
                 "status": "RUNNING", "targetArn": f"fleet:{_REG_FLEET_ID}",
                 "signalsToCollect": [],
                 "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["covered"] is False

    def test_covered_false_when_campaign_not_running(self):
        """Non-RUNNING campaign → covered=False."""
        cams = [{"campaignId": "camp-s", "campaignName": "Suspended",
                 "status": "SUSPENDED", "targetArn": f"fleet:{_REG_FLEET_ID}",
                 "signalsToCollect": ["s"],
                 "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        assert rec["dataCollection"]["covered"] is False

    def test_covered_false_when_no_campaigns(self):
        """Empty campaign list → covered=False."""
        rec = build_record(**_base_kwargs(campaigns=[]))
        assert rec["dataCollection"]["covered"] is False

    def test_signal_count_equals_len_signals_to_collect(self):
        """signalCount in output == len(signalsToCollect) from the source row."""
        cams = [{"campaignId": "camp-sc", "campaignName": "SC",
                 "status": "RUNNING", "targetArn": f"fleet:{_REG_FLEET_ID}",
                 "signalsToCollect": ["a", "b", "c"],
                 "createdAt": "2024-01-01T00:00:00+00:00"}]
        rec = build_record(**_base_kwargs(campaigns=cams))
        c = rec["dataCollection"]["campaigns"][0]
        assert c["signalCount"] == 3

# ---------------------------------------------------------------------------
# derive_source_line
# ---------------------------------------------------------------------------
_15M_MS = 15 * 60 * 1000   # 15-minute boundary in ms


class TestDeriveSourceLine:

    def test_failed_roster_read_gives_unknown(self):
        sl = derive_source_line(
            connection_type="onboard", live_tier=None,
            latest_message={"timestamp": _NOW_MS - 60_000, "source": "fleetwise"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "unknown"

    def test_failed_telemetry_read_gives_unknown(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "fwe"},
            latest_message=None, now_ms=_NOW_MS,
        )
        assert sl["kind"] == "unknown"

    def test_fleetwise_just_inside_15min_is_onboard_live(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "fwe"},
            latest_message={"timestamp": _NOW_MS - (_15M_MS - 1), "source": "fleetwise"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "onboard_live"
        assert sl["device"] == "fleetwise"

    def test_fleetwise_just_outside_15min_is_onboard_last(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "fwe"},
            latest_message={"timestamp": _NOW_MS - (_15M_MS + 1), "source": "fleetwise"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "onboard_last"
        assert sl["device"] == "fleetwise"

    def test_roster_mqtt_direct_fresh_is_onboard_live_simulator(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "mqtt_direct"},
            latest_message={"timestamp": _NOW_MS - (_15M_MS - 1), "source": "mqtt_direct"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "onboard_live"
        assert sl["device"] == "simulator"

    def test_roster_mqtt_direct_stale_is_onboard_last_simulator(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "mqtt_direct"},
            latest_message={"timestamp": _NOW_MS - (_15M_MS + 1), "source": "mqtt_direct"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "onboard_last"
        assert sl["device"] == "simulator"

    def test_onboard_no_message_is_none_kind(self):
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "mqtt_direct"},
            latest_message={"timestamp": None, "source": None},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "none"
        assert sl["device"] is None

    def test_cloud_with_message_is_feed_with_timestamp(self):
        sl = derive_source_line(
            connection_type="cloud",
            live_tier={"onRoster": False, "mode": None},
            latest_message={"timestamp": _NOW_MS - 3_600_000, "source": "cloud"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "feed"
        assert sl["lastReceivedAt"] is not None

    def test_cloud_no_message_is_feed_null_timestamp(self):
        sl = derive_source_line(
            connection_type="cloud",
            live_tier={"onRoster": False, "mode": None},
            latest_message={"timestamp": None, "source": None},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "feed"
        assert sl["lastReceivedAt"] is None

    def test_source_simulator_normalised_to_mqtt_direct(self):
        """'simulator' normalises to mqtt_direct → device='simulator' on roster."""
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "mqtt_direct"},
            latest_message={"timestamp": _NOW_MS - (_15M_MS - 1), "source": "simulator"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "onboard_live"
        assert sl["device"] == "simulator"

    def test_onboard_ts_zero_is_none_kind(self):
        """ts=0 must read as no message (kind=none), not onboard_last."""
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "fwe"},
            latest_message={"timestamp": 0, "source": "fleetwise"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "none", f"ts=0 → expected none, got {sl['kind']!r}"
        assert sl["lastReceivedAt"] is None

    def test_onboard_ts_negative_is_none_kind(self):
        """ts<0 must read as no message (kind=none)."""
        sl = derive_source_line(
            connection_type="onboard",
            live_tier={"onRoster": True, "mode": "fwe"},
            latest_message={"timestamp": -1, "source": "fleetwise"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "none", f"ts=-1 → expected none, got {sl['kind']!r}"

    def test_cloud_ts_negative_is_feed_null_time(self):
        """ts<0 on cloud must give lastReceivedAt=None, not a 1969 date."""
        sl = derive_source_line(
            connection_type="cloud",
            live_tier={"onRoster": False, "mode": None},
            latest_message={"timestamp": -1, "source": "cloud"},
            now_ms=_NOW_MS,
        )
        assert sl["kind"] == "feed"
        assert sl["lastReceivedAt"] is None, (
            f"ts=-1 on cloud should null lastReceivedAt, got {sl['lastReceivedAt']!r}"
        )

# ---------------------------------------------------------------------------
# list_page
# ---------------------------------------------------------------------------
_LIST_ROWS = [
    {"vin": "MRDTEST0000000001", "fleetId": "flt-a", "make": "Meridian",
     "model": "Electra-5", "year": 2024, "dataSource": "vehicle-telemetry"},
    {"vin": "MRDTEST0000000002", "fleetId": "flt-a", "make": "Meridian",
     "model": "Electra-7", "year": 2023, "dataSource": "cloud-telemetry"},
    {"vin": "MRDTEST0000000003", "fleetId": "flt-b", "make": "Meridian",
     "model": "Electra-5", "year": 2022, "dataSource": "vehicle-telemetry"},
]
_LIST_FT: dict[str, str | None] = {"flt-a": "rental", "flt-b": "delivery"}
_LIST_ROW_KEYS = {"vin", "make", "model", "modelYear", "fleetType", "connectionType"}


class TestListPage:

    def test_result_top_level_keys(self):
        assert set(list_page(_LIST_ROWS, _LIST_FT, {})) == {
            "data", "total", "nextPageToken"
        }

    def test_row_key_set(self):
        for row in list_page(_LIST_ROWS, _LIST_FT, {})["data"]:
            assert set(row) == _LIST_ROW_KEYS

    def test_rows_sorted_by_vin(self):
        rows = list(reversed(_LIST_ROWS))
        result = list_page(rows, _LIST_FT, {})
        vins = [r["vin"] for r in result["data"]]
        assert vins == sorted(vins)

    def test_vin_prefix_filter(self):
        result = list_page(_LIST_ROWS, _LIST_FT, {"vin": "MRDTEST00000000"})
        assert all(r["vin"].startswith("MRDTEST00000000") for r in result["data"])

    def test_model_exact_filter(self):
        result = list_page(_LIST_ROWS, _LIST_FT, {"model": "Electra-5"})
        assert all(r["model"] == "Electra-5" for r in result["data"])
        assert len(result["data"]) == 2

    def test_limit_respected(self):
        result = list_page(_LIST_ROWS, _LIST_FT, {"limit": "1"})
        assert len(result["data"]) == 1
        assert result["nextPageToken"] is not None

    def test_page_token_advances_to_next_page(self):
        p1 = list_page(_LIST_ROWS, _LIST_FT, {"limit": "1"})
        p2 = list_page(_LIST_ROWS, _LIST_FT,
                        {"limit": "1", "pageToken": p1["nextPageToken"]})
        assert p2["data"][0]["vin"] != p1["data"][0]["vin"]

    def test_bad_limit_raises_bad_request(self):
        with pytest.raises(maker.BadRequest):
            list_page(_LIST_ROWS, _LIST_FT, {"limit": "notanumber"})

    def test_limit_over_max_raises_bad_request(self):
        with pytest.raises(maker.BadRequest):
            list_page(_LIST_ROWS, _LIST_FT, {"limit": "201"})

    def test_bad_vin_chars_raises_bad_request(self):
        with pytest.raises(maker.BadRequest):
            list_page(_LIST_ROWS, _LIST_FT, {"vin": "!bad!"})

    def test_fleet_type_resolved_from_fleet_types_dict(self):
        result = list_page(_LIST_ROWS, _LIST_FT, {})
        r = next(r for r in result["data"] if r["vin"] == "MRDTEST0000000001")
        assert r["fleetType"] == "rental"

    def test_rows_without_vin_are_dropped(self):
        """Rows with no 'vin' key must not appear in the output."""
        rows = list(_LIST_ROWS) + [
            {"fleetId": "flt-a", "make": "Meridian", "model": "X",
             "year": 2024, "dataSource": "vehicle-telemetry"},  # no vin
        ]
        result = list_page(rows, _LIST_FT, {})
        assert len(result["data"]) == len(_LIST_ROWS)

    def test_duplicate_vin_appears_once(self):
        """Rows with the same VIN: only the first (after sort) survives."""
        dup = dict(_LIST_ROWS[0])  # same VIN as row 0
        rows = list(_LIST_ROWS) + [dup]
        result = list_page(rows, _LIST_FT, {})
        vins = [r["vin"] for r in result["data"]]
        assert len(vins) == len(set(vins))

    def test_list_page_drops_rows_without_fleet_id(self):
        """A row with no fleetId is excluded: record route would 404 it."""
        row_no_fleet = {
            "vin": "MRDTEST0000000099",
            "make": "Meridian", "model": "Electra-5",
            "year": 2024, "dataSource": "vehicle-telemetry",
        }  # no fleetId
        rows = list(_LIST_ROWS) + [row_no_fleet]
        result = list_page(rows, _LIST_FT, {})
        vins = [r["vin"] for r in result["data"]]
        assert "MRDTEST0000000099" not in vins, (
            "row without fleetId should be dropped from list output"
        )



# ---------------------------------------------------------------------------
# values agreement with main_api.vehicle_values.build_values (G8-D3)
# ---------------------------------------------------------------------------
_MAIN_API_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__),
    "..", "..", "..",       # tests/ -> fleet_intelligence/ -> services/ -> repo root
    "modules", "cms_ui", "source", "handlers", "main_api",
))


def _vehicle_values_mod():
    """Load vehicle_values via importlib (same technique as vehicle_snapshot/job.py)."""
    if _MAIN_API_DIR not in sys.path:
        sys.path.insert(0, _MAIN_API_DIR)
    return importlib.import_module("vehicle_values")


class TestValuesAgreement:

    def test_ok_snapshot_equals_build_values(self):
        """G8-D3: record['values'] == build_values(snap,'ok',{},None,row,ms)['values'] minus service."""
        vv = _vehicle_values_mod()
        snap, row = _snapshot_item(), _vehicle_row()
        bv = vv.build_values(snap, "ok", {}, None, row, _NOW_MS)["values"]
        expected = {k: v for k, v in bv.items() if k != "service"}
        rec = build_record(**_base_kwargs(snapshot_item=snap, snapshot_status="ok"))
        assert rec["values"] == expected

    def test_none_snapshot_equals_build_values(self):
        vv = _vehicle_values_mod()
        row = _vehicle_row()
        bv = vv.build_values(None, "none", {}, None, row, _NOW_MS)["values"]
        expected = {k: v for k, v in bv.items() if k != "service"}
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="none"))
        assert rec["values"] == expected

    def test_error_snapshot_equals_build_values(self):
        vv = _vehicle_values_mod()
        row = _vehicle_row()
        bv = vv.build_values(None, "error", {}, None, row, _NOW_MS)["values"]
        expected = {k: v for k, v in bv.items() if k != "service"}
        rec = build_record(**_base_kwargs(snapshot_item=None, snapshot_status="error"))
        assert rec["values"] == expected

    def test_row_with_odometer_fields_no_snapshot_equals_build_values(self):
        """G8-D3: row's odometer/fuelLevel/batterySoh used when snapshot absent."""
        vv = _vehicle_values_mod()
        row = _vehicle_row(odometer=Decimal("9999.0"),
                           fuelLevel=Decimal("55.0"),
                           batterySoh=Decimal("88.0"))
        bv = vv.build_values(None, "none", {}, None, row, _NOW_MS)["values"]
        expected = {k: v for k, v in bv.items() if k != "service"}
        rec = build_record(**_base_kwargs(
            vehicle_row=row, snapshot_item=None, snapshot_status="none"))
        assert rec["values"] == expected


# ---------------------------------------------------------------------------
# Architect additions (A2 check): unread recalls, strict bools, model filter
# ---------------------------------------------------------------------------
class TestArchitectChecks:

    def test_unavailable_recalls_have_null_data_not_empty_list(self):
        """An unread source must not read as "no recalls"."""
        for result in ({"available": False}, {"available": False, "reason": "not_in_cohort"}):
            assert build_record(**_base_kwargs(recall_result=result))["recalls"]["data"] is None

    def test_read_recalls_with_no_campaigns_have_empty_list(self):
        res = {**_recall_result_ok(), "campaigns": []}
        rec = build_record(**_base_kwargs(recall_result=res))
        assert rec["recalls"]["status"] == "ok"
        assert rec["recalls"]["data"] == []

    def test_recall_flags_are_strict_bools(self):
        res = _recall_result_ok()
        res["campaigns"][0].update(do_not_drive="false", park_outside=1, remedied="true")
        row = build_record(**_base_kwargs(recall_result=res))["recalls"]["data"][0]
        assert row["doNotDrive"] is None and row["parkOutside"] is None and row["remedied"] is None

    def test_recall_flags_true_and_false_pass_through(self):
        res = _recall_result_ok()
        res["campaigns"][0].update(do_not_drive=True, park_outside=False, remedied=False)
        row = build_record(**_base_kwargs(recall_result=res))["recalls"]["data"][0]
        assert row["doNotDrive"] is True and row["parkOutside"] is False and row["remedied"] is False

    def test_bad_model_filter_raises_bad_request(self):
        with pytest.raises(maker.BadRequest):
            list_page(_LIST_ROWS, _LIST_FT, {"model": "<script>"})


    def test_recent_mqtt_message_off_roster_is_not_live(self):
        """MQTT-direct reads live only on the roster (spec § D5 row 1); off it, last received."""
        for tier in ({"onRoster": False, "mode": None}, {"onRoster": False, "mode": "mqtt_direct"}):
            sl = derive_source_line(
                connection_type="onboard", live_tier=tier,
                latest_message={"timestamp": _NOW_MS - 60_000, "source": "mqtt_direct"},
                now_ms=_NOW_MS,
            )
            assert sl["kind"] == "onboard_last", tier
            assert sl["device"] == "simulator", tier


class TestFleetIdScrub:
    """vehicle_record._scrub_fleet_id (review 8.1 cycles 2-3): whole token, case-sensitive,
    4+ characters, tire-position keys only, allowlisted enums exempt."""

    def _scrub(self, obj, fid):
        from services.fleet_intelligence.vehicle_record import _scrub_fleet_id
        return _scrub_fleet_id(obj, fid)

    @staticmethod
    def _rec(**over):
        rec = {
            "vin": "MRDAZ01S0SC02GPD4",
            "identity": {"fleetType": "rental", "connectionType": "onboard", "make": "Meridian"},
            "values": {"tires": {"asOf": "2026-10-01", "basis": "history",
                                 "positions": {"FL": {"asOf": "2026-10-01"}}}},
            "recalls": {"status": "ok", "computedAt": None, "data": []},
        }
        rec.update(over)
        return rec

    def test_value_naming_the_id_is_nulled(self):
        rec = self._rec(note="Fleet ENT-RENTAL notes")
        assert self._scrub(rec, "ENT-RENTAL")["note"] is None

    def test_four_character_id_is_scrubbed_as_value_and_position_key(self):
        """The floor's leak side: a 4-character id is scrubbed (mutant: floor raised)."""
        rec = self._rec(note="ACME pool")
        rec["values"]["tires"]["positions"]["ACME"] = {"asOf": "2026-10-01"}
        out = self._scrub(rec, "ACME")
        assert out["note"] is None
        assert set(out["values"]["tires"]["positions"]) == {"FL"}

    def test_matching_is_case_sensitive(self):
        """A fleet id RENTAL or Good must not null 'rental' or 'good'."""
        rec = self._rec(note="good")
        assert self._scrub(rec, "Good")["note"] == "good"
        assert self._scrub(rec, "RENTAL")["identity"]["fleetType"] == "rental"

    def test_allowlisted_enums_are_exempt(self):
        assert self._scrub(self._rec(), "rental")["identity"]["fleetType"] == "rental"
        assert self._scrub(self._rec(), "onboard")["identity"]["connectionType"] == "onboard"

    def test_schema_keys_are_never_dropped(self):
        """A fleet named like a schema key leaves the record's key set unchanged."""
        rec = self._rec()
        for fid in ("recalls", "Recalls", "values", "status", "data"):
            out = self._scrub(self._rec(), fid)
            assert set(out) == set(rec), fid
            assert set(out["recalls"]) == {"status", "computedAt", "data"}, fid

    def test_substring_inside_a_longer_token_is_kept(self):
        assert self._scrub(self._rec(), "SC02")["vin"] == "MRDAZ01S0SC02GPD4"

    def test_short_ids_are_ignored(self):
        assert self._scrub(self._rec(note="MRD"), "MRD")["note"] == "MRD"
