"""SF2 (security-review-g2-c1 W2): maker-row response projection.

PRD Must 7 — no driver, location, or trip data stored on quality_investigation rows.
D5 spec: when cmd_item.purpose == 'quality_investigation' the inlined response is
project_maker_answer(payload), never the raw payload.  Other rows: byte-for-byte unchanged.

Mutant-to-test mapping (each mutant listed here MUST cause a test failure):
  M1 — projection skipped for maker rows:
       test_qi_row_response_is_projected FAILS (driver_id present in stored response)
  M2 — purpose read from payload instead of cmd_item:
       test_purpose_read_from_row_not_payload FAILS (projected, driver_id absent)
  M3 — non-allowlisted signal kept (e.g. gpslatitude):
       test_project_maker_answer_drops_non_allowlisted_signal FAILS
  M4 — extra top-level key kept (e.g. driver_id):
       test_project_maker_answer_drops_extra_top_level_keys FAILS
  M5 — extra per-dtc key kept (e.g. occurrence_count):
       test_project_maker_answer_drops_extra_per_dtc_keys FAILS
  M6 — non-maker row projected:
       test_non_qi_row_response_is_stored_raw FAILS (driver_id absent)
"""
import importlib
import os
import sys

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# sys.path setup — mirrors conftest.py + adds project root for services.*
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(__file__)
_COMMANDS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
_SERVICES_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_PROJECT_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_CONNECTOR_ROOT = os.path.normpath(
    os.path.join(_HERE, "..", "..", "connectors", "oem1")
)
for _p in (_PACKAGE_DIR, _COMMANDS_DIR, _SERVICES_ROOT, _PROJECT_ROOT, _CONNECTOR_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Environment — same values as test_maker_read_no_dtc_history.py
# ---------------------------------------------------------------------------
_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["DTC_HISTORY_TABLE"] = _DTC_HISTORY_TABLE

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
_VIN = "MRDAZ01S0SR033L7G"


@pytest.fixture
def aws_mocked():
    with mock_aws():
        yield


@pytest.fixture
def tables(aws_mocked):
    client = boto3.client("dynamodb", region_name=_REGION)
    client.create_table(
        TableName=_COMMANDS_TABLE,
        KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    client.create_table(
        TableName=_DTC_HISTORY_TABLE,
        KeySchema=[
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "timestamp", "AttributeType": "N"},
            {"AttributeName": "activeCode", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "active-code-index",
            "KeySchema": [
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "activeCode", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb = boto3.resource("dynamodb", region_name=_REGION)
    yield ddb.Table(_COMMANDS_TABLE), ddb.Table(_DTC_HISTORY_TABLE)


@pytest.fixture
def mod(tables):
    sys.modules.pop("command_response_handler", None)
    import command_response_handler as m
    importlib.reload(m)
    yield m


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _seed(cmd_table, command_id: str, *, purpose: str | None = None) -> None:
    item = {
        "commandId": command_id,
        "vehicleId": _VIN,
        "vin": _VIN,
        "commandType": "read_dtcs",
        "status": "SENT",
        "timestamp": 1785854347000,
    }
    if purpose is not None:
        item["purpose"] = purpose
    cmd_table.put_item(Item=item)


def _dirty_event(command_id: str, *, payload_purpose: str | None = None) -> dict:
    """IoT SOVD event carrying forbidden fields (Must 7) plus a valid SOVD body."""
    ev = {
        "topic": f"cms/commands/things/{_VIN}/executions/corr-sf2-001/sovd/response",
        "commandId": command_id,
        "correlationId": "corr-sf2-001",
        "commandType": "read_dtcs",
        "status": "SUCCEEDED",
        # Must 7 — forbidden fields:
        "driver_id": "drv-999",
        "location": {"lat": 42.3601, "lng": -71.0589},
        "trip_id": "trip-abc",
        "components": {
            "ECU_ENGINE": {
                "id": "ECU_ENGINE",
                "protocol": "ISO 15765-4",
                # extra per-ECU key
                "firmware_signature": "deadbeef",
                "dtcs": [{
                    "code": "P0420",
                    "status": "confirmed",
                    # extra per-DTC key
                    "occurrence_count": 3,
                    "first_seen_ms": 1000,
                    "last_seen_ms": 2000,
                    "freeze_frame": {
                        "engineRpm": {"value": 2350, "unit": "rpm",
                                      "timestamp": "2026-11-10T14:00:05Z"},
                        # Must 7 — forbidden signal:
                        "gpslatitude": {"value": 42.3601, "unit": "deg",
                                        "timestamp": "2026-11-10T14:00:05Z"},
                    },
                }],
            }
        },
    }
    if payload_purpose is not None:
        ev["purpose"] = payload_purpose
    return ev


def _real_simulator_event(command_id: str) -> dict:
    """Sidecar answer matching facts.md § 'Sidecar answers' (read_dtcs).

    Uses six of the simulator's signal names (uds_freeze_frame_fixtures._ALL_SIGNALS),
    a read_identity component with actual/expected versions, and clean field names.
    """
    return {
        "topic": f"cms/commands/things/{_VIN}/executions/corr-sf2-002/sovd/response",
        "commandId": command_id,
        "correlationId": "corr-sf2-002",
        "commandType": "read_dtcs",
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "id": "ECU_ENGINE",
                "protocol": "ISO 15765-4",
                "dtcs": [{
                    "code": "P0420",
                    "status": "confirmed",
                    "occurrence_count": 1,
                    "first_seen_ms": 1785854000000,
                    "last_seen_ms": 1785854347000,
                    "freeze_frame": {
                        "engineRpm":       {"value": 2350,  "unit": "rpm",    "timestamp": "2026-11-10T14:00:05Z"},
                        "coolantTemp":     {"value": 92,    "unit": "C",      "timestamp": "2026-11-10T14:00:05Z"},
                        "vehicleSpeed":    {"value": 83,    "unit": "km/h",   "timestamp": "2026-11-10T14:00:05Z"},
                        "engineLoad":      {"value": 65,    "unit": "%",      "timestamp": "2026-11-10T14:00:05Z"},
                        "throttlePosition":{"value": 42,    "unit": "%",      "timestamp": "2026-11-10T14:00:05Z"},
                        "fuelTrim":        {"value": -4,    "unit": "%",      "timestamp": "2026-11-10T14:00:05Z"},
                    },
                }],
            },
            "TCU": {
                "id": "TCU",
                "actual": {"sw_version": "2.1.0-abc", "hw_version": "rev-B"},
                "expected": {"sw_version": "2.1.0-abc", "hw_version": "rev-B"},
                "delta": {"sw": False, "hw": False},
            },
        },
    }


def _get_stored_response(cmd_table, command_id: str) -> dict | None:
    item = cmd_table.get_item(Key={"commandId": command_id}).get("Item", {})
    return item.get("response")


# ===========================================================================
# MUST 1 — quality_investigation row: projected; other rows: raw (unchanged)
# ===========================================================================

def test_qi_row_response_is_projected(tables, mod):
    """MUST 1 / Mutant M1: quality_investigation rows must store the projected response.

    A payload carrying driver_id, location, trip_id must NOT appear in the stored
    response attribute.  Mutant M1 (skip projection for maker rows) causes this test
    to FAIL because driver_id is present in the stored response.
    """
    cmd_table, _ = tables
    _seed(cmd_table, "cmd-sf2-qi-01", purpose="quality_investigation")
    mod.handler(_dirty_event("cmd-sf2-qi-01"), None)

    resp = _get_stored_response(cmd_table, "cmd-sf2-qi-01")
    assert resp is not None, "Response must be stored on the command row"

    forbidden = {k: resp.get(k) for k in ("driver_id", "location", "trip_id")
                 if k in resp}
    assert not forbidden, (
        f"Forbidden Must-7 fields found in stored response: {forbidden}. "
        "Mutant M1 (projection skipped) would cause this failure."
    )


def test_non_qi_row_response_is_stored_raw(tables, mod):
    """MUST 1 / Mutant M6: non-quality_investigation rows store the raw payload unchanged.

    A row without purpose must retain driver_id in its stored response.
    Mutant M6 (project all rows) would remove driver_id, causing this test to FAIL.
    """
    cmd_table, _ = tables
    _seed(cmd_table, "cmd-sf2-raw-01")  # no purpose
    mod.handler(_dirty_event("cmd-sf2-raw-01"), None)

    resp = _get_stored_response(cmd_table, "cmd-sf2-raw-01")
    assert resp is not None, "Response must be stored on non-qi row"
    assert "driver_id" in resp, (
        "Raw payload must be stored verbatim for non-qi rows (driver_id expected). "
        "Mutant M6 (project all rows) would cause this failure."
    )


def test_purpose_read_from_row_not_payload(tables, mod):
    """MUST 1 / Mutant M2: purpose must come from the commands row, never the payload.

    Row has NO purpose; payload carries purpose='quality_investigation'.
    Real code: cmd_item.get('purpose') is None → not projected → driver_id stored.
    Mutant M2: payload.get('purpose') is 'quality_investigation' → projected →
    driver_id absent → test FAILS.
    """
    cmd_table, _ = tables
    _seed(cmd_table, "cmd-sf2-payload-purpose-01")  # no purpose on the row
    mod.handler(
        _dirty_event("cmd-sf2-payload-purpose-01",
                     payload_purpose="quality_investigation"),
        None,
    )

    resp = _get_stored_response(cmd_table, "cmd-sf2-payload-purpose-01")
    assert resp is not None
    assert "driver_id" in resp, (
        "purpose on the payload only must NOT trigger projection; "
        "driver_id must be present. "
        "Mutant M2 (read purpose from payload) would cause this failure."
    )


# ===========================================================================
# MUST 2 — project_maker_answer field allowlist (pure-function tests)
# ===========================================================================

def test_project_maker_answer_drops_extra_top_level_keys(mod):
    """MUST 2 / Mutant M4: extra top-level keys must be stripped.

    Mutant M4 (keep extra top-level keys) causes this test to FAIL.
    """
    dirty = {
        "status": "SUCCEEDED",
        "retry_after_ms": 900,
        "driver_id": "drv-999",
        "location": {"lat": 42.3601, "lng": -71.0589},
        "trip_id": "trip-abc",
        "components": {},
    }
    out = mod.project_maker_answer(dirty)
    assert "driver_id" not in out, "driver_id must be dropped by projection (M4 catches this)"
    assert "location" not in out, "location must be dropped by projection"
    assert "trip_id" not in out, "trip_id must be dropped by projection"
    assert "status" in out
    assert "retry_after_ms" in out
    assert "components" in out


def test_project_maker_answer_drops_extra_per_dtc_keys(mod):
    """MUST 2 / Mutant M5: extra per-DTC keys (occurrence_count, first_seen_ms) must be stripped.

    Mutant M5 (keep extra DTC keys) causes this test to FAIL.
    """
    dirty = {
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "dtcs": [{
                    "code": "P0420",
                    "status": "confirmed",
                    "occurrence_count": 3,
                    "first_seen_ms": 1000,
                    "last_seen_ms": 2000,
                    "freeze_frame": {},
                }]
            }
        },
    }
    out = mod.project_maker_answer(dirty)
    dtc = out["components"]["ECU_ENGINE"]["dtcs"][0]
    assert "occurrence_count" not in dtc, "occurrence_count must be dropped (M5 catches this)"
    assert "first_seen_ms" not in dtc, "first_seen_ms must be dropped"
    assert "last_seen_ms" not in dtc, "last_seen_ms must be dropped"
    assert dtc["code"] == "P0420"
    assert dtc["status"] == "confirmed"


def test_project_maker_answer_drops_extra_per_component_keys(mod):
    """MUST 2: extra per-component keys (firmware_signature, protocol) must be stripped."""
    dirty = {
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "id": "ECU_ENGINE",
                "protocol": "ISO 15765-4",
                "firmware_signature": "deadbeef",
                "dtcs": [],
            }
        },
    }
    out = mod.project_maker_answer(dirty)
    comp = out["components"]["ECU_ENGINE"]
    assert "firmware_signature" not in comp
    assert "protocol" not in comp
    assert "id" not in comp


# ===========================================================================
# MUST 3 — freeze_frame signal allowlist
# ===========================================================================

def test_project_maker_answer_drops_non_allowlisted_signal(mod):
    """MUST 3 / Mutant M3: gpslatitude must be dropped by the signal allowlist.

    This is the exact attack shape from W2: a valid device cert publishes a
    freeze_frame carrying gpslatitude.  Mutant M3 (keep non-allowlisted signals)
    causes this test to FAIL.
    """
    dirty = {
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "dtcs": [{
                    "code": "P0420",
                    "status": "confirmed",
                    "freeze_frame": {
                        "engineRpm":    {"value": 2350, "unit": "rpm",  "timestamp": "2026-11-10T14:00:05Z"},
                        "gpslatitude":  {"value": 42.3601, "unit": "deg", "timestamp": "2026-11-10T14:00:05Z"},
                        "latlng":       {"value": 42.3601, "unit": "deg", "timestamp": None},
                        "vehiclelatitude": {"value": 42.3601, "unit": "deg", "timestamp": None},
                        "driverposition":  {"value": 42.3601, "unit": "deg", "timestamp": None},
                    },
                }],
            }
        },
    }
    out = mod.project_maker_answer(dirty)
    ff = out["components"]["ECU_ENGINE"]["dtcs"][0]["freeze_frame"]
    assert "gpslatitude" not in ff, (
        "gpslatitude must be dropped (all-lowercase joined name, the W2 attack shape). "
        "Mutant M3 (keep non-allowlisted signals) would cause this failure."
    )
    assert "latlng" not in ff
    assert "vehiclelatitude" not in ff
    assert "driverposition" not in ff
    # The one allowlisted signal must survive
    assert "engineRpm" in ff, "engineRpm must be kept (it is in the allowlist)"


def test_project_maker_answer_signal_allowlist_pins_to_fixture(mod):
    """MUST 3: the in-handler allowlist must equal _ALL_SIGNALS from the fixture.

    Importing from services.simulation.uds_freeze_frame_fixtures pins the two sets
    to the same definition so they cannot silently diverge.  Uses _ALL_SIGNALS
    (the full vocabulary covering both combustion and EV signals) instead of the
    old six-signal _REQUIRED_SIGNALS.
    """
    import services.simulation.uds_freeze_frame_fixtures as fx
    assert mod._PMR_FREEZE_FRAME_ALLOWLIST == fx._ALL_SIGNALS, (
        "project_maker_answer's signal allowlist must equal "
        "uds_freeze_frame_fixtures._ALL_SIGNALS"
    )


# ===========================================================================
# MUST 4 — dirty payload + real simulator answer round-trip
# ===========================================================================

def test_project_maker_answer_dirty_payload_nothing_forbidden_stored(tables, mod):
    """MUST 4 (dirty payload): all forbidden fields absent from stored response."""
    cmd_table, _ = tables
    _seed(cmd_table, "cmd-sf2-dirty-02", purpose="quality_investigation")
    mod.handler(_dirty_event("cmd-sf2-dirty-02"), None)

    resp = _get_stored_response(cmd_table, "cmd-sf2-dirty-02")
    assert resp is not None

    # top-level forbidden fields
    for field in ("driver_id", "location", "trip_id"):
        assert field not in resp, f"Must-7 field {field!r} must not be stored"

    # extra per-component key
    if "components" in resp and "ECU_ENGINE" in resp["components"]:
        comp = resp["components"]["ECU_ENGINE"]
        assert "firmware_signature" not in comp, "extra ECU key must be dropped"
        if comp.get("dtcs"):
            dtc = comp["dtcs"][0]
            for extra in ("occurrence_count", "first_seen_ms", "last_seen_ms"):
                assert extra not in dtc, f"extra DTC key {extra!r} must be dropped"
            ff = dtc.get("freeze_frame", {})
            assert "gpslatitude" not in ff, "gpslatitude must be dropped"
            assert "engineRpm" in ff, "engineRpm must survive projection"


def test_project_maker_answer_real_simulator_answer_keeps_data(tables, mod):
    """MUST 4 (real shape): codes, statuses, 6 signals, and versions survive projection."""
    cmd_table, _ = tables
    _seed(cmd_table, "cmd-sf2-real-01", purpose="quality_investigation")
    mod.handler(_real_simulator_event("cmd-sf2-real-01"), None)

    resp = _get_stored_response(cmd_table, "cmd-sf2-real-01")
    assert resp is not None, "Response must be stored"
    assert resp.get("status") == "SUCCEEDED"

    comps = resp.get("components", {})
    assert "ECU_ENGINE" in comps, "ECU_ENGINE component must be retained"
    dtcs = comps["ECU_ENGINE"].get("dtcs", [])
    assert len(dtcs) == 1
    assert dtcs[0]["code"] == "P0420"
    assert dtcs[0]["status"] == "confirmed"

    # All 6 required signals must survive
    ff = dtcs[0].get("freeze_frame", {})
    for sig in ("engineRpm", "coolantTemp", "vehicleSpeed",
                "engineLoad", "throttlePosition", "fuelTrim"):
        assert sig in ff, f"Required signal {sig!r} must survive projection"
        assert ff[sig]["value"] is not None

    # versions (read_identity component)
    assert "TCU" in comps, "TCU component must be retained"
    tcu = comps["TCU"]
    assert tcu.get("actual", {}).get("sw_version") == "2.1.0-abc"
    assert tcu.get("actual", {}).get("hw_version") == "rev-B"
    assert tcu.get("expected", {}).get("sw_version") == "2.1.0-abc"
    # extra key 'delta' must be dropped
    assert "delta" not in tcu, "extra component key 'delta' must be dropped"


# ===========================================================================
# MUST 5 — every vocabulary signal (all powertrains) survives PMR projection
# ===========================================================================

def test_project_maker_answer_all_vocabulary_signals_survive(mod):
    """Every signal in _ALL_SIGNALS must pass through _pmr_freeze_frame unchanged.

    Covers EV signals (motorSpeed, hvBatteryVoltage, stateOfCharge, lvBatteryVoltage)
    and chassis signals (wheelSpeedFrontLeft, …, brakePressure) added with the EV
    freeze-frame split.  Parity test: allowlist == _ALL_SIGNALS is enforced by
    test_project_maker_answer_signal_allowlist_pins_to_fixture; this test confirms
    the projection function actually passes each signal through.
    """
    import services.simulation.uds_freeze_frame_fixtures as fx

    # Build a fake freeze_frame carrying every vocabulary signal with plausible values.
    units = fx._SIGNAL_UNITS
    fake_ff = {
        name: {'value': 1.0, 'unit': unit, 'timestamp': '2026-11-11T12:00:00Z'}
        for name, unit in units.items()
    }

    result = mod._pmr_freeze_frame(fake_ff)

    for name in fx._ALL_SIGNALS:
        assert name in result, (
            f"Vocabulary signal {name!r} was dropped by _pmr_freeze_frame. "
            "If it is missing from _PMR_FREEZE_FRAME_ALLOWLIST the parity test "
            "above should have caught it — check that test too."
        )
        assert result[name]['value'] == 1.0, (
            f"Signal {name!r} value must pass through unchanged"
        )
