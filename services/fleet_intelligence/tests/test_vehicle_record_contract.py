"""Vehicle-record API contract test (task 8.2 S1.1).

Invokes the real index.handler for both vehicle routes on fixed inputs.

  UPDATE_VEHICLE_RECORD_CONTRACT=1 pytest ... test_vehicle_record_contract.py
      → regenerates modules/connected_services_ui/src/api/__fixtures__/vehicle-record-contract.json

  pytest ... test_vehicle_record_contract.py
      → asserts the fixture matches handler output on the same fixed inputs.

Killed mutants:
  - fleetId added to build_record output → test fails (scrub removes it or key count differs)
  - sourceLine kind wrong (onboard_live vs onboard_last) → test fails
  - batteryCharge=0 → None → test fails (real-0 positive control; null is a different value)
  - covered=True → False when campaigns have signals → test fails
"""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import pathlib
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

# Re-use event/invoke/seam helpers from the route test (D11 constraint).
from services.fleet_intelligence.tests.test_vehicle_record_routes import (
    _CS_CLAIMS,
    _FID,
    _VID,
    _VIN,
    _body,
    _default_seam_patches,
    _event,
    _invoke,
    _vehicle_row,
)

# ---------------------------------------------------------------------------
# Fixed clock — 2026-10-05T02:00:00Z (epoch ms = 1_791_165_600_000)
# ---------------------------------------------------------------------------

_CI_NOW_MS = 1_791_165_600_000

# Record cases run as platform-admin, the one group that sees owner attributes (inServiceDate, spec
# 2026-12-17-platform-core-modules question 10); record_onboard_live_connected_services is the same car for a
# connected-services caller, who gets inServiceDate null.
_ADMIN_CLAIMS = {"cognito:groups": "platform-admin"}

# ---------------------------------------------------------------------------
# Fixture path
# ---------------------------------------------------------------------------

_FIXTURE_PATH = (
    pathlib.Path(__file__).parents[3]
    / "modules" / "connected_services_ui" / "src"
    / "api" / "__fixtures__" / "vehicle-record-contract.json"
)

# ---------------------------------------------------------------------------
# Second fleet id (for list cases)
# ---------------------------------------------------------------------------

_FID_B = "flt-delivery-002"

# ---------------------------------------------------------------------------
# Fixed test data
# ---------------------------------------------------------------------------

_STARTING_FACTS: dict = {
    "make": "Meridian",
    "model": "Azimuth",
    "modelYear": 2024,
    "bodyType": "sedan",
    "powertrain": "bev",
    "inServiceDate": "2024-03-15",
    "batteryCapacityKwh": Decimal("82.5"),
}

_SNAPSHOT_LIVE: dict = {
    "vehicleId": _VID,
    "runDate": "2026-10-04",
    "dataThrough": "2026-10-04T23:00:00+00:00",
    "computedAt": "2026-10-05T01:30:00+00:00",
    "odometer": {
        "value": Decimal("21406.7"),
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
    },
    # batteryCharge=0 — a real zero, not null; positive control for the 0-vs-null guard.
    "batteryCharge": {
        "value": Decimal("0"),
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
    },
    "batteryHealth": {
        "value": Decimal("91.5"),
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
    },
    "batteryAge": {
        "value": 412,
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
    },
    "tires": {
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
        "positions": {
            "frontLeft": {
                "treadDepthMm": Decimal("7.2"),
                "pressurePsi": 35,
                "wearCategory": "good",
                "needsReplacement": False,
                "asOf": "2026-10-04T22:00:00+00:00",
            },
            "frontRight": {
                "treadDepthMm": Decimal("6.8"),
                "pressurePsi": 34,
                "wearCategory": "good",
                "needsReplacement": False,
                "asOf": "2026-10-04T22:00:00+00:00",
            },
        },
    },
    "faults": {
        "open": 0,
        "history": 3,
        "asOf": "2026-10-04T22:00:00+00:00",
        "basis": "snapshot",
    },
}

_FAULT_ROW: dict = {
    "vin": _VIN,
    "fleetId": _FID,
    "code": "P0AA0",
    "firstSeen": "2026-09-01",
    "lastSeen": "2026-10-04",
    "occurrences": 3,
    "severityBand": "p3",
    "system": "battery",
    "componentId": "BAT-001",
    "status": "open",
    "repairedOn": None,
}

_FINDING_ROW: dict = {
    "vin": _VIN,
    "fleetId": _FID,
    "kind": "health.battery",
    "severity": "warning",
    "headline": "Battery charge dropping faster than expected",
    "computedAt": "2026-10-04T01:00:00+00:00",
    "expiresAt": "2026-11-04T01:00:00+00:00",
}

_RECALL_OK: dict = {
    "available": True,
    "computed_at": "2026-10-05T00:00:00+00:00",
    "campaigns": [
        {
            "campaign_id": "NHTSA-2026-001",
            "recall_class": "safety",
            "do_not_drive": True,
            "park_outside": False,
            "safety_text": "Stop driving immediately and park outside",
            "component": "battery",
            "remedy_available_from": "2026-11-01",
            "received_date": "2026-09-15",
            "match_basis": "vin",
            "confirming_code": "P0AA0",
            "confirming_seen_on": "2026-10-01",
            "remedied": False,
            "remedied_on": None,
        }
    ],
}

# The car's model row (D12): body type, powertrain and battery come from here, joined on name AND version.
_MODEL_NAME = "Azimuth"
_MODEL_VERSION = 1
_MODEL_ROW: dict = {
    "pk": f"MODEL#{_MODEL_NAME}#{_MODEL_VERSION}",
    "sk": f"MODEL#{_MODEL_NAME}",
    "bodyType": "sedan",
    "powertrain": "EV",
    "batteryCapacityKwh": Decimal("82.5"),
}


def _model_row_fake(vehicle_row: dict):
    """Returns the model row only for the car's own name and version (any other version reads as no row)."""
    if (vehicle_row.get("modelManifestName") == _MODEL_NAME
            and str(vehicle_row.get("modelManifestVersion")) == str(_MODEL_VERSION)):
        return dict(_MODEL_ROW)
    return None


# Vehicle row joined to the model, with the new top-level inServiceDate. startingFacts stays to show it is ignored.
_RECORDED_ROW: dict = {
    "startingFacts": _STARTING_FACTS,
    "modelManifestName": _MODEL_NAME,
    "modelManifestVersion": _MODEL_VERSION,
    "inServiceDate": "2024-03-15",
}

# Two RUNNING campaigns with signals → covered=True
_CAMPAIGNS_LIVE: list[dict] = [
    {
        "campaignId": "cam-veh-001",
        "campaignName": "Battery Telemetry",
        "status": "RUNNING",
        "targetArn": f"vehicle:{_VIN}",
        "signalsToCollect": ["Battery_StateOfCharge", "Battery_Temperature"],
        "createdAt": "2026-09-01T00:00:00+00:00",
    },
    {
        "campaignId": "cam-all-002",
        "campaignName": "Motor Diagnostics",
        "status": "RUNNING",
        "targetArn": "all",
        "signalsToCollect": ["MotorSpeed"],
        "createdAt": "2026-09-15T00:00:00+00:00",
    },
]

# One RUNNING campaign with empty signals → covered=False
_CAMPAIGNS_NO_SIGNAL: list[dict] = [
    {
        "campaignId": "cam-veh-003",
        "campaignName": "Health Monitor",
        "status": "RUNNING",
        "targetArn": f"vehicle:{_VIN}",
        "signalsToCollect": [],
        "createdAt": "2026-10-01T00:00:00+00:00",
    },
]

# Fixed timestamps (epoch-ms)
_TS_2MIN_AGO = _CI_NOW_MS - 2 * 60 * 1_000          # 2026-10-05T01:58:00Z → fleetwise live
_TS_3DAYS_AGO = _CI_NOW_MS - 3 * 24 * 3_600 * 1_000  # 2026-10-02T02:00:00Z → onboard_last
_TS_1DAY_AGO = _CI_NOW_MS - 1 * 24 * 3_600 * 1_000   # 2026-10-04T02:00:00Z → cloud feed

# ---------------------------------------------------------------------------
# List rows — 5 rows across 2 fleets, mixed connection types
# ---------------------------------------------------------------------------

_LIST_ROWS: list[dict] = [
    {
        "vehicleId": "VEH-001", "vin": _VIN,
        "fleetId": _FID, "dataSource": "vehicle-telemetry",
        "make": "Meridian", "model": "Azimuth", "year": 2024,
    },
    {
        "vehicleId": "VEH-002", "vin": "MRDTEST0000000002",
        "fleetId": _FID, "dataSource": "cloud-telemetry",
        "make": "Meridian", "model": "Azimuth", "year": 2024,
    },
    {
        "vehicleId": "VEH-003", "vin": "MRDTEST0000000003",
        "fleetId": _FID, "dataSource": "cloud-oem1",
        "make": "Meridian", "model": "Azimuth", "year": 2024,
    },
    {
        "vehicleId": "VEH-004", "vin": "ZZZTEST0000000004",
        "fleetId": _FID_B, "dataSource": "vehicle-telemetry",
        "make": "Meridian", "model": "Courier", "year": 2023,
    },
    {
        "vehicleId": "VEH-005", "vin": "ZZZTEST0000000005",
        "fleetId": _FID_B, "dataSource": "cloud-telemetry",
        "make": "Meridian", "model": "Courier", "year": 2023,
    },
]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fleet_type_mock(mapping: dict) -> MagicMock:
    """MagicMock for read_fleet_type that dispatches by fleet id."""
    m = MagicMock()
    m.side_effect = lambda fid: mapping.get(fid)
    return m


def _ci(event: dict, *, seams: dict | None = None) -> dict:
    """Invoke index.handler with a fixed clock and patched seams.

    Wraps _invoke from test_vehicle_record_routes, adding a time.time patch
    so now_ms inside handle_record is deterministic.
    """
    with patch("time.time", return_value=_CI_NOW_MS / 1000.0):
        return _invoke(event, seams=seams)


def _re(vin: str = _VIN, *, qs: dict | None = None, claims: dict | None = None) -> dict:
    """Record GET event (platform-admin unless ``claims`` is given)."""
    return _event(
        "GET",
        "/api/v1/fleet-intelligence/population/vehicles/{vin}",
        claims=claims or _ADMIN_CLAIMS,
        path_params={"vin": vin},
        qs=qs or {},
    )


def _le(qs: dict | None = None) -> dict:
    """List GET event."""
    return _event(
        "GET",
        "/api/v1/fleet-intelligence/population/vehicles",
        claims=_CS_CLAIMS,
        path_params={},
        qs=qs or {},
    )


def _entry(resp: dict) -> dict:
    return {"status": resp["statusCode"], "body": json.loads(resp["body"])}


# ---------------------------------------------------------------------------
# Build contract
# ---------------------------------------------------------------------------


def _onboard_live_seams() -> dict:
    return {
        "resolve_vehicle": (_vehicle_row(**_RECORDED_ROW), _FID),
        "read_model_row": MagicMock(side_effect=_model_row_fake),
        "read_fleet_type": "rental",
        "read_snapshot": (_SNAPSHOT_LIVE, "ok"),
        "read_fault_rows": ([_FAULT_ROW], "2026-10-04"),
        "read_finding_rows": [_FINDING_ROW],
        "read_recalls": _RECALL_OK,
        "read_campaigns": _CAMPAIGNS_LIVE,
        "read_live_tier": {"onRoster": True, "mode": "mqtt_direct"},
        "read_latest_message": {"timestamp": _TS_2MIN_AGO, "source": "fleetwise"},
    }


def _build_contract() -> dict:  # noqa: PLR0914
    from services.fleet_intelligence.vehicle_record import _REGISTRY_DOWN  # noqa: PLC0415

    return {
        # ── Record cases ──────────────────────────────────────────────────
        # G8-D11: onboard car, startingFacts, snapshot ok, batteryCharge=0 (real zero),
        # two tire positions, faults open=0/history=3, one fault code, one finding,
        # recalls ok with one do-not-drive campaign, two RUNNING campaigns with signals,
        # fleetwise message 2 min old → onboard_live/fleetwise.
        "record_onboard_live": _entry(_ci(_re(), seams=_onboard_live_seams())),

        # G8-D11: snapshot none, no odometer/fuelLevel/batterySoh in vehicle row,
        # faults/findings views unavailable, recalls unavailable, campaigns failed read,
        # onboard, no message ever → sourceLine kind=none.
        "record_no_snapshot": _entry(_ci(
            _re(),
            seams={
                "resolve_vehicle": (_vehicle_row(), _FID),  # no odometer/fuelLevel/batterySoh
                "read_fleet_type": "delivery",
                "read_snapshot": (None, "none"),
                "read_fault_rows": (None, None),      # view unavailable
                "read_finding_rows": None,            # view unavailable
                "read_recalls": {"available": False},
                "read_campaigns": None,               # failed read
                "read_live_tier": {"onRoster": False, "mode": None},
                "read_latest_message": {"timestamp": None, "source": None},
            },
        )),

        # G8-D11: snapshot read error, otherwise same data as live;
        # live tier read failed → sourceLine kind=unknown.
        "record_snapshot_error": _entry(_ci(
            _re(),
            seams={
                "resolve_vehicle": (_vehicle_row(**_RECORDED_ROW), _FID),
                "read_model_row": MagicMock(side_effect=_model_row_fake),
                "read_fleet_type": "rental",
                "read_snapshot": (None, "error"),
                "read_fault_rows": ([_FAULT_ROW], "2026-10-04"),
                "read_finding_rows": [_FINDING_ROW],
                "read_recalls": _RECALL_OK,
                "read_campaigns": _CAMPAIGNS_LIVE,
                "read_live_tier": None,               # failed → sourceLine unknown
                "read_latest_message": {"timestamp": _TS_2MIN_AGO, "source": "fleetwise"},
            },
        )),

        # G8-D11: onboard, on roster mqtt_direct, message 3 days old → onboard_last/simulator;
        # one RUNNING campaign with no signals → covered=false.
        "record_onboard_last": _entry(_ci(
            _re(),
            seams={
                "resolve_vehicle": (_vehicle_row(), _FID),
                "read_fleet_type": "field",
                "read_snapshot": (None, "none"),
                "read_fault_rows": ([], None),
                "read_finding_rows": [],
                "read_recalls": {"available": False},
                "read_campaigns": _CAMPAIGNS_NO_SIGNAL,
                "read_live_tier": {"onRoster": True, "mode": "mqtt_direct"},
                "read_latest_message": {"timestamp": _TS_3DAYS_AGO, "source": "simulator"},
            },
        )),

        # G8-D11: cloud-telemetry, message 1 day old; recalls not_in_cohort.
        "record_cloud_feed": _entry(_ci(
            _re(),
            seams={
                "resolve_vehicle": (
                    _vehicle_row(dataSource="cloud-telemetry"), _FID,
                ),
                "read_fleet_type": "public",
                "read_snapshot": (None, "none"),
                "read_fault_rows": ([], None),
                "read_finding_rows": [],
                "read_recalls": {"available": False, "reason": "not_in_cohort"},
                # read_campaigns not called for cloud cars; default seam won't be reached
                "read_live_tier": {"onRoster": False, "mode": None},
                "read_latest_message": {"timestamp": _TS_1DAY_AGO, "source": "feed"},
            },
        )),

        # G8-D11: cloud-oem1, no message ever.
        "record_cloud_nothing_yet": _entry(_ci(
            _re(),
            seams={
                "resolve_vehicle": (
                    _vehicle_row(dataSource="cloud-oem1"), _FID,
                ),
                "read_fleet_type": "city",
                "read_snapshot": (None, "none"),
                "read_fault_rows": ([], None),
                "read_finding_rows": [],
                "read_recalls": {"available": False},
                "read_live_tier": {"onRoster": False, "mode": None},
                "read_latest_message": {"timestamp": None, "source": None},
            },
        )),

        # G8-D11: bad VIN → 400 before any read.
        "record_400": _entry(_ci(
            _re(vin="INVALID!VIN"),
        )),

        # G8-D11: registry has no vehicle → 404.
        "record_404": _entry(_ci(
            _re(),
            seams={"resolve_vehicle": None},
        )),

        # G8-D11: registry read failed → 503.
        "record_503": _entry(_ci(
            _re(),
            seams={"resolve_vehicle": _REGISTRY_DOWN},
        )),

        # ── List cases ────────────────────────────────────────────────────
        # G8-D11: 5 rows across 2 fleets (rental/delivery), mixed connection types,
        # default limit → all 5 rows, nextPageToken=null.
        "list_all": _entry(_ci(
            _le(),
            seams={
                "scan_vehicles": _LIST_ROWS,
                "read_fleet_type": _fleet_type_mock({_FID: "rental", _FID_B: "delivery"}),
            },
        )),

        # G8-D11: same rows, limit=2 → first 2 rows + nextPageToken.
        "list_first_page": _entry(_ci(
            _le(qs={"limit": "2"}),
            seams={
                "scan_vehicles": _LIST_ROWS,
                "read_fleet_type": _fleet_type_mock({_FID: "rental", _FID_B: "delivery"}),
            },
        )),

        # G8-D11: vin=<one full VIN>, limit=2 → exactly one match.
        "list_one_match": _entry(_ci(
            _le(qs={"vin": _VIN, "limit": "2"}),
            seams={
                "scan_vehicles": _LIST_ROWS,
                "read_fleet_type": _fleet_type_mock({_FID: "rental", _FID_B: "delivery"}),
            },
        )),

        # G8-D11: vin=<shared prefix>, limit=2 → two matches.
        "list_two_matches": _entry(_ci(
            _le(qs={"vin": "ZZZTEST", "limit": "2"}),
            seams={
                "scan_vehicles": _LIST_ROWS,
                "read_fleet_type": _fleet_type_mock({_FID: "rental", _FID_B: "delivery"}),
            },
        )),

        # G8-D11: vin=AAATTT, limit=2 → no match (AAATTT is not a prefix of any fixture VIN).
        # ZZZ is not used here because it IS a prefix of ZZZTEST000000000[45], giving two matches.
        "list_zero": _entry(_ci(
            _le(qs={"vin": "AAATTT", "limit": "2"}),
            seams={
                "scan_vehicles": _LIST_ROWS,
                "read_fleet_type": _fleet_type_mock({_FID: "rental", _FID_B: "delivery"}),
            },
        )),

        # G8-D11: bad vin prefix → 400.
        "list_400": _entry(_ci(_le(qs={"vin": "!bad"}))),

        # G8-D11: scan failed → 503.
        "list_503": _entry(_ci(
            _le(),
            seams={"scan_vehicles": None},
        )),

        # Question 10: record_onboard_live for a connected-services caller → identity.inServiceDate null.
        "record_onboard_live_connected_services": _entry(_ci(_re(claims=_CS_CLAIMS), seams=_onboard_live_seams())),
    }


# ---------------------------------------------------------------------------
# Test
# ---------------------------------------------------------------------------


def test_vehicle_record_contract_file_matches_handlers() -> None:
    """vehicle-record-contract.json is the exact output of the real handlers on fixed inputs.

    Killed mutants:
    - fleetId key added to build_record return value → test detects unexpected key or
      scrub removes it and the value differs from the unscrubbed contract case
    - batteryCharge value=0 → None → test fails (real-0 positive control)
    - sourceLine kind wrong → test fails
    - covered=True → False → test fails
    """
    contract = _build_contract()

    if os.environ.get("UPDATE_VEHICLE_RECORD_CONTRACT") == "1":
        _FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FIXTURE_PATH.write_text(
            json.dumps(contract, indent=2, ensure_ascii=False) + "\n"
        )
        pytest.skip(
            "vehicle-record-contract.json regenerated — "
            "re-run without UPDATE_VEHICLE_RECORD_CONTRACT=1 to assert"
        )

    assert _FIXTURE_PATH.exists(), (
        f"vehicle-record-contract.json not found at {_FIXTURE_PATH}.\n"
        "Run with UPDATE_VEHICLE_RECORD_CONTRACT=1 to generate it."
    )
    on_disk = json.loads(_FIXTURE_PATH.read_text())
    if contract != on_disk:
        diff = "\n".join(difflib.unified_diff(
            json.dumps(on_disk, indent=2).splitlines(),
            json.dumps(contract, indent=2).splitlines(),
            fromfile="on_disk", tofile="from_handlers", lineterm="",
        ))
        pytest.fail(
            "vehicle-record-contract.json does not match handler output.\n"
            "Run with UPDATE_VEHICLE_RECORD_CONTRACT=1 to regenerate.\n\n"
            + diff
        )
