# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Tests for fwe_manifest_move_guard_clients.build_clients() (2c T3.1-2).

All tests use botocore Stubbers — no network, credentials intentionally unset.
Guards five mutants:
  M1  roster ignored                    → test_moving_cars_roster_included
  M2  non-RUNNING tasks counted         → test_moving_cars_non_running_excluded
  M3  guard not installed               → test_guard_installed_before_clients
  M4  another container's env read      → test_describe_tasks_no_other_env_in_result
  M5  highest version by string compare → test_current_signal_ids_int_version_compare

LIVE-TESTS section (gated LIVE_TESTS=1) is at the bottom.
"""
from __future__ import annotations

import os
import sys
import types
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber

# ---------------------------------------------------------------------------
# sys.path: add deployment/scripts/ so the module can be imported
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
for _p in (_REPO_ROOT, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import readonly_guard as _rg  # noqa: E402

# ---------------------------------------------------------------------------
# Log capture helper (for secret-absence assertion)
# ---------------------------------------------------------------------------

import logging
from contextlib import contextmanager


@contextmanager
def _capture_logs(logger_name=None, level=logging.DEBUG):
    """Context manager that captures log records during the block."""
    records: list[logging.LogRecord] = []

    class _Handler(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Handler()
    logger = logging.getLogger(logger_name)
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(level)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)

# ---------------------------------------------------------------------------
# Module guard — fail clearly if file doesn't exist yet
# ---------------------------------------------------------------------------
try:
    import fwe_manifest_move_guard_clients as _mod  # noqa: E402
    _MISSING = None
except ImportError:
    _mod = None  # type: ignore[assignment]
    _MISSING = "fwe_manifest_move_guard_clients not found — T3.1-2 not shipped"


def _require_mod():
    if _mod is None:
        pytest.fail(_MISSING)


# ---------------------------------------------------------------------------
# Credential isolation + guard teardown fixture
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Strip real AWS creds; install dummy creds so boto3 accepts the Session."""
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")  # S4: block real network calls
    yield
    # Restore original _make_api_call after each test so the process guard
    # installed by one test does not affect the next test's Stubber wiring.
    _rg._uninstall_process_guard_for_tests()


# ---------------------------------------------------------------------------
# Factory helpers
# ---------------------------------------------------------------------------

STAGE = "staging"
REGION = "us-west-2"
CLUSTER = f"cms-{STAGE}-simulation"
FAMILY = f"cms-{STAGE}-fwe-agent"
VEH_TABLE = f"cms-{STAGE}-storage-vehicles"
MODEL_TABLE = f"cms-{STAGE}-model-manifest"
DM_TABLE = f"cms-{STAGE}-decoder-manifest"
PLAN_TABLE = f"cms-{STAGE}-storage-live-plan"
TEL_TABLE = f"cms-{STAGE}-storage-telemetry"
CAT_TABLE = f"cms-{STAGE}-signal-catalog"


def _make_args(stage=STAGE, region=REGION, target=None, target_local=False):
    args = types.SimpleNamespace(
        stage=stage, region=region, target=target, target_local=target_local
    )
    return args


def _make_clients(stage=STAGE, region=REGION, config=None):
    """Build a _Clients instance backed by a fresh Session with no guard.

    Uses a minimal stub config so powertrain() works without a live YAML file.
    """
    _require_mod()
    session = boto3.Session(
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name=region,
    )
    if config is None:
        config = {
            "alwaysKeep": {"ranges": [[300, 324], [901, 909]]},
            "models": {
                "MERIDIAN-AZIMUTH": {
                    "powertrain": "HYBRID",
                    "decoderManifestRef": "meridian-azimuth-v1",
                    "keepSignals": [],
                    "dropSignals": [],
                },
            },
        }
    return _mod._Clients(stage, region, session, config)


# ---------------------------------------------------------------------------
# M1 — roster included  (mutant: roster ignored → liveTier car not returned)
# ---------------------------------------------------------------------------

def test_moving_cars_roster_included():
    """A car on the roster with state='live' appears in moving_cars as liveTier=True."""
    _require_mod()
    clients = _make_clients()

    ddb_resource = clients._ddb
    ecs_client = clients._ecs

    # --- Stub vehicles Scan: one car on MERIDIAN-AZIMUTH
    veh_client = ddb_resource.meta.client
    with Stubber(veh_client) as stub_veh, Stubber(ecs_client) as stub_ecs:
        # Vehicles Scan
        stub_veh.add_response(
            "scan",
            {
                "Items": [
                    {"vehicleId": {"S": "VIN001"}, "vin": {"S": "VIN001"}, "fuelType": {"S": "electric"},
                     "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
                ],
                "Count": 1,
                "ScannedCount": 1,
            },
            expected_params=None,
        )
        # ECS ListTasks → empty (no running tasks)
        stub_ecs.add_response(
            "list_tasks",
            {"taskArns": [], "ResponseMetadata": {}},
            expected_params=None,
        )
        # Roster Query → VIN001 is live
        stub_veh.add_response(
            "query",
            {
                "Items": [
                    {"planDate": {"S": "roster"}, "sk": {"S": "VIN001"}, "state": {"S": "live"}},
                ],
                "Count": 1,
                "ScannedCount": 1,
            },
            expected_params=None,
        )

        cars = clients.moving_cars("MERIDIAN-AZIMUTH")

    assert len(cars) == 1
    assert cars[0]["vin"] == "VIN001"
    assert cars[0]["liveTier"] is True  # M1 guard: roster must be counted


def test_moving_cars_roster_excludes_non_live_state():
    """Roster items with state != 'live' are excluded."""
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [
            {"vehicleId": {"S": "VIN001"}, "vin": {"S": "VIN001"}, "fuelType": {"NULL": True},
             "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
        ], "Count": 1}, None)
        se.add_response("list_tasks", {"taskArns": []}, None)
        # Roster item exists but state is 'pending', not 'live'
        sv.add_response("query", {"Items": [
            {"planDate": {"S": "roster"}, "sk": {"S": "VIN001"}, "state": {"S": "pending"}},
        ], "Count": 1}, None)

        cars = clients.moving_cars("MERIDIAN-AZIMUTH")

    assert cars == [], "non-live roster items must not appear in moving_cars"


# ---------------------------------------------------------------------------
# M2 — non-RUNNING tasks excluded (mutant: skip lastStatus check → stopped tasks appear)
# ---------------------------------------------------------------------------

def test_moving_cars_non_running_excluded():
    """A task whose lastStatus is STOPPED must not contribute a VIN."""
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        # Vehicle VIN001 is on the model
        sv.add_response("scan", {"Items": [
            {"vehicleId": {"S": "VIN001"}, "vin": {"S": "VIN001"}, "fuelType": {"NULL": True},
             "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
        ], "Count": 1}, None)
        # ListTasks returns one ARN
        se.add_response("list_tasks", {"taskArns": ["arn:aws:ecs:us-west-2:123:task/abc"]}, None)
        # DescribeTasks: task is STOPPED (desiredStatus RUNNING but lastStatus STOPPED)
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:aws:ecs:us-west-2:123:task/abc",
            "lastStatus": "STOPPED",
            "overrides": {"containerOverrides": [
                {"name": "fwe-agent", "environment": [
                    {"name": "VEHICLE_NAME", "value": "VIN001"},
                ]},
            ]},
        }]}, None)
        # Roster → empty
        sv.add_response("query", {"Items": [], "Count": 0}, None)

        cars = clients.moving_cars("MERIDIAN-AZIMUTH")

    assert cars == [], "STOPPED task must not add VIN — M2 guard"


def test_moving_cars_running_task_included():
    """A RUNNING task's fwe-agent VEHICLE_NAME appears in moving_cars."""
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [
            {"vehicleId": {"S": "VIN002"}, "vin": {"S": "VIN002"}, "fuelType": {"S": "hybrid"},
             "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
        ], "Count": 1}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/t1"]}, None)
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/t1",
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {"name": "fwe-agent", "environment": [
                    {"name": "VEHICLE_NAME", "value": "VIN002"},
                ]},
            ]},
        }]}, None)
        sv.add_response("query", {"Items": [], "Count": 0}, None)

        cars = clients.moving_cars("MERIDIAN-AZIMUTH")

    assert len(cars) == 1
    assert cars[0]["vin"] == "VIN002"
    assert cars[0]["liveTier"] is False


# ---------------------------------------------------------------------------
# M3 — session-scoped guard (not process guard)
# (mutant: use install_process_guard() → process guard installed)
# ---------------------------------------------------------------------------

def test_guard_installed_before_clients():
    """build_clients uses a session-scoped guard, NOT the process guard.

    After build_clients: process_guard_installed() must be False — the process guard
    was never called, so other sessions in the same process remain writable.
    """
    _require_mod()
    with patch.object(_mod, "load_config", return_value={}):
        _mod.build_clients(_make_args())

    assert not _rg.process_guard_installed(), (
        "process guard must NOT be installed after build_clients — C1: "
        "install_process_guard() must not be called; use install(session) instead"
    )


def test_write_through_session_raises_guard_on_session_clients():
    """After build_clients, writes through the returned session's clients raise ReadOnlyViolation."""
    _require_mod()
    with patch.object(_mod, "load_config", return_value={}):
        clients = _mod.build_clients(_make_args())

    # Session-level guard refuses writes on the guarded session's DDB client
    with pytest.raises(_rg.ReadOnlyViolation):
        clients._ddb.meta.client.put_item(
            TableName="any-table", Item={"pk": {"S": "x"}}
        )


def test_fresh_client_not_refused_after_build_clients():
    """A write through a fresh boto3 client (separate from build_clients' session) is not refused.

    The session-scoped guard only covers build_clients' own session; a separate
    client must be able to reach its Stubber for pointer writes.  Catches the
    mutant where install_process_guard() is used instead of install(session).
    """
    _require_mod()
    with patch.object(_mod, "load_config", return_value={}):
        _mod.build_clients(_make_args())

    assert not _rg.process_guard_installed(), "process guard must not be installed"

    # Fresh client — independent of build_clients' session
    fresh_client = boto3.client(
        "dynamodb",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name="us-west-2",
    )
    with Stubber(fresh_client) as stub:
        stub.add_response("put_item", {}, None)
        # Must NOT raise — process guard absent, so the Stubber intercepts
        fresh_client.put_item(TableName="any", Item={"pk": {"S": "v"}})

def test_describe_tasks_only_fwe_agent_vin_used():
    """When vehicle-ecu and fwe-agent both carry VEHICLE_NAME, only fwe-agent's value is used.

    Container order: vehicle-ecu first (with VEHICLE_NAME=WRONG-VIN), fwe-agent second
    (with VEHICLE_NAME=VIN003).
    Correct code: reads only fwe-agent → VIN003 in result.
    M4 mutant (no name guard): reads vehicle-ecu first → WRONG-VIN used; with the
    break-after-first-container structure, VIN003 is never reached.

    Also asserts SUPER-SECRET-VALUE-XYZ (a credential in vehicle-ecu's env) is not
    present in repr(cars) or any log record — it must never be read, stored, or logged.
    """
    _require_mod()
    import logging
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [
            {"vehicleId": {"S": "VIN003"}, "vin": {"S": "VIN003"}, "fuelType": {"NULL": True},
             "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
        ], "Count": 1}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/t2"]}, None)
        # vehicle-ecu FIRST (with a VEHICLE_NAME that is NOT VIN003),
        # fwe-agent SECOND (the one that should be read).
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/t2",
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {
                    "name": "vehicle-ecu",
                    "environment": [
                        {"name": "VEHICLE_NAME", "value": "WRONG-VIN"},
                        {"name": "SECRET_API_KEY", "value": "SUPER-SECRET-VALUE-XYZ"},
                    ],
                },
                {
                    "name": "fwe-agent",
                    "environment": [
                        {"name": "VEHICLE_NAME", "value": "VIN003"},
                    ],
                },
            ]},
        }]}, None)
        sv.add_response("query", {"Items": [], "Count": 0}, None)

        with _capture_logs() as log_records:
            cars = clients.moving_cars("MERIDIAN-AZIMUTH")

    # VIN003 must appear (from fwe-agent's VEHICLE_NAME), not WRONG-VIN
    vins = [c["vin"] for c in cars]
    assert "VIN003" in vins, f"VIN003 must be in result; got {vins} — M4 guard"
    assert "WRONG-VIN" not in vins, (
        f"WRONG-VIN from vehicle-ecu container must not be in result — M4 guard"
    )

    # SUPER-SECRET-VALUE-XYZ must not appear in repr(cars) or any captured log record
    cars_repr = repr(cars)
    assert "SUPER-SECRET-VALUE-XYZ" not in cars_repr, (
        "credential value must not appear in repr(cars)"
    )
    for record in log_records:
        assert "SUPER-SECRET-VALUE-XYZ" not in record.getMessage(), (
            f"credential value must not appear in log record: {record.getMessage()!r}"
        )


# ---------------------------------------------------------------------------
# M5 — highest version by int compare, not string compare
# (mutant: use str comparison → "2" > "10" lexically → wrong version picked)
# ---------------------------------------------------------------------------

def test_version_key_uses_int_compare():
    """_version_key must use int comparison: version '10' > '2' (not '2' > '10' lexically).

    Directly tests the static method so the mutant (str(v) instead of int(v)) is caught
    without DDB involvement.
    """
    _require_mod()
    items = [
        {"modelManifestVersion": "2", "decoderManifestRef": "ref-v2"},
        {"modelManifestVersion": "10", "decoderManifestRef": "ref-v10"},
    ]
    best = max(items, key=_mod._Clients._version_key)
    assert best["decoderManifestRef"] == "ref-v10", (
        f"int compare must pick version 10 over version 2; got {best} — M5 guard"
    )


# ---------------------------------------------------------------------------
# current_signal_ids — D2 resolution, no baseline (spec 2026-12-07-retire-cms-fleet-model)
# ---------------------------------------------------------------------------

def test_current_signal_ids_no_model_is_empty_no_baseline_read():
    """A vehicle with no model decodes nothing: empty set, and no pointer read at all (the Stubber fails on an
    unqueued call, so a baseline CURRENT_BUILD read would raise)."""
    _require_mod()
    clients = _make_clients()
    clients._model_scan_cache = []
    veh_client = clients._ddb.meta.client

    with Stubber(veh_client) as sv:
        sv.add_response("get_item", {"Item": {"vehicleId": {"S": "VNONE"}}}, None)
        ids = clients.current_signal_ids("VNONE")
        sv.assert_no_pending_responses()

    assert ids == set()


def test_current_signal_ids_unpublished_ref_is_empty_no_baseline_read():
    """A model whose decoderManifestRef has no published pointer resolves to no manifest: one pointer read for the
    model's own ref, no baseline read, empty set. (run_guard_for_move only evaluates ACTIVE models, and an ACTIVE
    model always has a published pointer — T7.5 — so this is not the 2c fail-open.)"""
    _require_mod()
    clients = _make_clients()
    clients._model_scan_cache = [
        {"pk": "MODEL#MERIDIAN-AZIMUTH#1", "sk": "MODEL#MERIDIAN-AZIMUTH", "status": "ACTIVE",
         "modelManifestVersion": "1", "decoderManifestRef": "meridian-azimuth-v1"},
    ]
    veh_client = clients._ddb.meta.client
    with Stubber(veh_client) as sv:
        sv.add_response("get_item", {"Item": {"vehicleId": {"S": "VAZ"},
                                              "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}}}, None)
        sv.add_response("get_item", {},
                        {"TableName": "cms-staging-decoder-manifest",
                         "Key": {"pk": "DECODER#meridian-azimuth-v1#1", "sk": "CURRENT_BUILD"}})
        ids = clients.current_signal_ids("VAZ")
        sv.assert_no_pending_responses()
    assert ids == set()


def test_current_signal_ids_published_ref():
    """The car's ACTIVE model's ref pointer → its MANIFEST signal IDs."""
    _require_mod()
    clients = _make_clients()
    clients._model_scan_cache = [
        {"pk": "MODEL#MERIDIAN-AZIMUTH#1", "sk": "MODEL#MERIDIAN-AZIMUTH", "status": "ACTIVE",
         "modelManifestVersion": "1", "decoderManifestRef": "meridian-azimuth-v1"},
    ]
    veh_client = clients._ddb.meta.client
    with Stubber(veh_client) as sv:
        sv.add_response("get_item", {"Item": {"vehicleId": {"S": "VAZ"},
                                              "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}}}, None)
        sv.add_response("get_item", {"Item": {"syncId": {"S": "meridian-azimuth-v1@abc"}}}, None)
        sv.add_response("get_item", {"Item": {"signalIds": {"NS": ["66", "251"]}}}, None)
        ids = clients.current_signal_ids("VAZ")
    assert ids == {66, 251}


# ---------------------------------------------------------------------------
# active_model_refs / draft_model_refs
# ---------------------------------------------------------------------------

def test_draft_model_refs_returns_only_draft_rows():
    """draft_model_refs lists DRAFT models (highest version) and active_model_refs only ACTIVE ones."""
    _require_mod()
    clients = _make_clients()
    clients._model_scan_cache = [
        {"sk": "MODEL#MERIDIAN-AZIMUTH", "status": "ACTIVE", "modelManifestVersion": "1",
         "decoderManifestRef": "meridian-azimuth-v1"},
        {"sk": "MODEL#MERIDIAN-GALE", "status": "DRAFT", "modelManifestVersion": "1",
         "decoderManifestRef": "meridian-gale-v1"},
        {"sk": "MODEL#MERIDIAN-GALE", "status": "DRAFT", "modelManifestVersion": "2",
         "decoderManifestRef": "meridian-gale-v2"},
        {"sk": "MODEL#OLD", "status": "INACTIVE", "modelManifestVersion": "1", "decoderManifestRef": "old-v1"},
    ]
    assert clients.draft_model_refs() == [("MERIDIAN-GALE", "meridian-gale-v2")]
    assert clients.active_model_refs() == [("MERIDIAN-AZIMUTH", "meridian-azimuth-v1")]


def test_target_local_uses_candidate_rows_not_baseline(monkeypatch):
    """target == "local" builds the target from decoder_rows.candidate_rows (no DECODER#<retired base>#1 query)."""
    _require_mod()
    import decoder_rows  # type: ignore
    clients = _make_clients()
    clients._catalog_cache = [{"signal_id": 66, "json_field": "speed"}]
    seen = {}

    def _candidate_rows(ids):
        seen["ids"] = ids
        return [{"sk": "SIGNAL_DECODER#Vehicle.Speed", "signalId": 66,
                 "fullyQualifiedName": "Vehicle.Speed"}]

    monkeypatch.setattr(decoder_rows, "catalog_ids", lambda catalog: {"Vehicle.Speed": 66})
    monkeypatch.setattr(decoder_rows, "candidate_rows", _candidate_rows)
    monkeypatch.setattr(_mod, "signal_set", lambda model, catalog, rows, config: (rows, []))
    with Stubber(clients._ddb.meta.client) as sv:   # any DDB call raises: nothing is queued
        ids = clients.target_signal_ids("MERIDIAN-AZIMUTH", "local")
    assert seen["ids"] == {"Vehicle.Speed": 66}
    assert ids == {66} | set(range(901, 910))


# ---------------------------------------------------------------------------
# observed_signal_ids — basic mapping + 5 000-row cap
# ---------------------------------------------------------------------------

def test_observed_signal_ids_maps_json_field_to_id():
    """Telemetry fields are mapped to signal IDs via catalog json_field."""
    _require_mod()
    clients = _make_clients()

    # Pre-populate catalog cache: ev_soc → 276
    clients._catalog_cache = [
        {"json_field": "ev_soc", "signal_id": "276", "signal_group": "ev_charging"},
        {"json_field": "speed", "signal_id": "1", "signal_group": "ADAS"},
    ]
    # Pre-populate model scan + vehicle lookup for _resolve_sync_id (not needed for catalog path,
    # but observed_signal_ids still builds field_to_id before querying)
    veh_client = clients._ddb.meta.client

    with Stubber(veh_client) as sv:
        # Telemetry query
        sv.add_response("query", {
            "Items": [
                {
                    "vehicleId": {"S": "VTELEM"},
                    "timestamp": {"N": "1700000000000"},
                    "ev_soc": {"N": "80"},
                    "speed": {"N": "55"},
                    "unknown_field": {"N": "0"},
                },
            ],
            "Count": 1,
        }, None)

        ids = clients.observed_signal_ids("VTELEM", hours=24)

    assert 276 in ids, "ev_soc should map to signal_id 276"
    assert 1 in ids, "speed should map to signal_id 1"


def test_observed_signal_ids_cap_at_5000():
    """With the 20 000-row cap, 5 000 rows do NOT trigger cap (capped=False)."""
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = [
        {"json_field": "speed", "signal_id": "1", "signal_group": "ADAS"},
    ]
    veh_client = clients._ddb.meta.client

    # Build 5 000 rows in one response (no pagination needed)
    rows_5000 = [
        {"vehicleId": {"S": "VCAP"}, "timestamp": {"N": str(i)}, "speed": {"N": "10"}}
        for i in range(5000)
    ]
    with Stubber(veh_client) as sv:
        sv.add_response("query", {
            "Items": rows_5000,
            "Count": 5000,
        }, None)

        result = clients.observed_signal_ids("VCAP", hours=1)

    assert isinstance(result, _mod._CappedSet), "must return _CappedSet"
    assert result.capped is False, "5 000 rows < 20 000 cap; capped must be False"


# ---------------------------------------------------------------------------
# target_signal_ids — sync ID path
# ---------------------------------------------------------------------------

def test_target_signal_ids_by_sync_id():
    """target_signal_ids with a sync ID returns that MANIFEST item's signalIds."""
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client

    with Stubber(veh_client) as sv:
        sv.add_response("get_item", {
            "Item": {"signalIds": {"NS": ["42", "43", "44"]}},
        }, None)

        ids = clients.target_signal_ids("MERIDIAN-AZIMUTH", "some-sync-id")

    assert ids == {42, 43, 44}


def test_target_signal_ids_none_returns_empty():
    """target_signal_ids(model, None) returns empty set."""
    _require_mod()
    clients = _make_clients()
    assert clients.target_signal_ids("MERIDIAN-AZIMUTH", None) == set()


# ---------------------------------------------------------------------------
# powertrain
# ---------------------------------------------------------------------------

def test_powertrain_reads_from_config():
    """powertrain() returns the value from the config dict."""
    _require_mod()
    clients = _make_clients()
    assert clients.powertrain("MERIDIAN-AZIMUTH") == "HYBRID"


def test_powertrain_unknown_model():
    """powertrain() returns 'UNKNOWN' for unrecognised models."""
    _require_mod()
    clients = _make_clients()
    assert clients.powertrain("NOT-A-REAL-MODEL") == "UNKNOWN"


# ---------------------------------------------------------------------------
# Write through session raises (guard integration)
# ---------------------------------------------------------------------------

def test_write_through_session_raises_after_guard():
    """After build_clients, any write through the returned session raises ReadOnlyViolation."""
    _require_mod()
    with patch.object(_mod, "load_config", return_value={}):
        clients = _mod.build_clients(_make_args())

    with pytest.raises(_rg.ReadOnlyViolation):
        clients._ddb.meta.client.put_item(
            TableName="any-table", Item={"pk": {"S": "x"}}
        )


# ---------------------------------------------------------------------------
# W2 — GuardReadError for VIN-less fwe-agent task
# (mutant: VIN-less task skipped silently → no error)
# ---------------------------------------------------------------------------

def test_moving_cars_vinless_fwe_agent_raises():
    """A RUNNING fwe-agent task with no VEHICLE_NAME raises GuardReadError.

    Catches mutant: VIN-less task skipped silently.
    """
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [], "Count": 0}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/vinless"]}, None)
        # fwe-agent container exists but has no VEHICLE_NAME entry at all
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/vinless",
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {
                    "name": "fwe-agent",
                    "environment": [
                        {"name": "SOME_OTHER_VAR", "value": "not-a-vin"},
                    ],
                },
            ]},
        }]}, None)

        with pytest.raises(_mod.GuardReadError, match="VEHICLE_NAME"):
            clients.moving_cars("MERIDIAN-AZIMUTH")


def test_moving_cars_vinless_empty_value_raises():
    """A RUNNING fwe-agent task with VEHICLE_NAME='' raises GuardReadError."""
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [], "Count": 0}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/empty-vin"]}, None)
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/empty-vin",
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {"name": "fwe-agent", "environment": [
                    {"name": "VEHICLE_NAME", "value": ""},
                ]},
            ]},
        }]}, None)

        with pytest.raises(_mod.GuardReadError):
            clients.moving_cars("MERIDIAN-AZIMUTH")


# ---------------------------------------------------------------------------
# W4 — observed_signal_ids pagination: two pages, signal only on page 2
# (mutant mut5: first page only → signal on page 2 not in result)
# ---------------------------------------------------------------------------

def test_observed_signal_ids_two_pages_signal_on_page2():
    """observed_signal_ids follows LastEvaluatedKey: a signal only in page 2 is returned.

    Catches mut5 (first page only: breaks loop after page 1 regardless of LastEvaluatedKey).
    """
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = [
        {"json_field": "ev_soc", "signal_id": "276", "signal_group": "ev_charging"},
        {"json_field": "speed", "signal_id": "1", "signal_group": "ADAS"},
    ]
    veh_client = clients._ddb.meta.client

    with Stubber(veh_client) as sv:
        # Page 1: items without ev_soc, with LastEvaluatedKey
        sv.add_response("query", {
            "Items": [
                {"vehicleId": {"S": "VPAGE"}, "timestamp": {"N": "2000"}, "speed": {"N": "55"}},
            ],
            "Count": 1,
            "LastEvaluatedKey": {"vehicleId": {"S": "VPAGE"}, "timestamp": {"N": "2000"}},
        }, None)
        # Page 2: contains ev_soc (the reader signal), no more pages
        sv.add_response("query", {
            "Items": [
                {"vehicleId": {"S": "VPAGE"}, "timestamp": {"N": "1000"}, "ev_soc": {"N": "80"}},
            ],
            "Count": 1,
        }, None)

        ids = clients.observed_signal_ids("VPAGE", hours=24)

    assert 276 in ids, (
        f"ev_soc (signal 276) from page 2 must be in observed_signal_ids; got {ids} — catches mut5"
    )
    assert 1 in ids, "speed from page 1 must also be present"


def test_observed_signal_ids_cap_at_20000():
    """observed_signal_ids stops and sets capped=True after 20 000 rows."""
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = [
        {"json_field": "speed", "signal_id": "1", "signal_group": "ADAS"},
    ]
    veh_client = clients._ddb.meta.client

    rows_20k = [
        {"vehicleId": {"S": "VCAP"}, "timestamp": {"N": str(i)}, "speed": {"N": "10"}}
        for i in range(20000)
    ]
    with Stubber(veh_client) as sv:
        sv.add_response("query", {
            "Items": rows_20k,
            "Count": 20000,
            "LastEvaluatedKey": {"vehicleId": {"S": "VCAP"}, "timestamp": {"N": "9999"}},
        }, None)

        result = clients.observed_signal_ids("VCAP", hours=1)

    assert isinstance(result, _mod._CappedSet), "must return _CappedSet when capped"
    assert result.capped is True


def test_observed_signal_ids_no_cap_below_20000():
    """5 000 rows with more pages: pagination continues (capped=False at 5k)."""
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = [
        {"json_field": "speed", "signal_id": "1", "signal_group": "ADAS"},
    ]
    veh_client = clients._ddb.meta.client

    rows_5k = [
        {"vehicleId": {"S": "VNOCAP"}, "timestamp": {"N": str(i)}, "speed": {"N": "5"}}
        for i in range(5000)
    ]
    with Stubber(veh_client) as sv:
        # First page: 5000 rows + LastEvaluatedKey
        sv.add_response("query", {
            "Items": rows_5k,
            "Count": 5000,
            "LastEvaluatedKey": {"vehicleId": {"S": "VNOCAP"}, "timestamp": {"N": "4999"}},
        }, None)
        # Second page: empty (no more rows)
        sv.add_response("query", {
            "Items": [],
            "Count": 0,
        }, None)

        result = clients.observed_signal_ids("VNOCAP", hours=1)

    assert isinstance(result, _mod._CappedSet)
    assert result.capped is False, "5000 rows < 20000 cap; capped must be False"


# ---------------------------------------------------------------------------
# Caching — vehicles Scan and ECS listing shared across two moving_cars calls
# ---------------------------------------------------------------------------

def test_vehicles_scan_cached_across_two_model_calls():
    """The vehicles Scan runs exactly once even when moving_cars is called for two models.

    Sets up only ONE scan stub response; the second moving_cars call reuses the cache.
    If the implementation does two scans, the second raises StubResponseError.
    """
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        # ONE vehicles scan for all models
        sv.add_response("scan", {"Items": [
            {"vehicleId": {"S": "VIN-A"}, "vin": {"S": "VIN-A"}, "fuelType": {"S": "electric"},
             "modelManifestName": {"S": "MERIDIAN-AZIMUTH"}},
            {"vehicleId": {"S": "VIN-B"}, "vin": {"S": "VIN-B"}, "fuelType": {"S": "hybrid"},
             "modelManifestName": {"S": "MERIDIAN-ZEPHYR"}},
        ], "Count": 2}, None)
        # ONE ECS list_tasks (cached)
        se.add_response("list_tasks", {"taskArns": []}, None)
        # First moving_cars roster query
        sv.add_response("query", {"Items": [], "Count": 0}, None)
        # ECS cache reused for second moving_cars call; only new roster query
        sv.add_response("query", {"Items": [], "Count": 0}, None)

        cars_a = clients.moving_cars("MERIDIAN-AZIMUTH")
        cars_b = clients.moving_cars("MERIDIAN-ZEPHYR")

    # No StubResponseError → scan was used only once
    assert isinstance(cars_a, list)
    assert isinstance(cars_b, list)

@pytest.mark.skipif(
    not os.environ.get("LIVE_TESTS"),
    reason="LIVE_TESTS=1 required",
)
@pytest.mark.integration
def test_live_moving_cars_azimuth():
    """LIVE: moving_cars('MERIDIAN-AZIMUTH') returns a list of car dicts."""
    _require_mod()
    with patch.object(_mod, "load_config", return_value=_mod.load_config()):
        clients = _mod.build_clients(_make_args())
    cars = clients.moving_cars("MERIDIAN-AZIMUTH")
    assert isinstance(cars, list)
    for car in cars:
        assert "vin" in car
        assert "liveTier" in car


@pytest.mark.skipif(
    not os.environ.get("LIVE_TESTS"),
    reason="LIVE_TESTS=1 required",
)
@pytest.mark.integration
def test_live_current_signal_ids():
    """LIVE: current_signal_ids for one real car returns a non-empty set of ints."""
    _require_mod()
    with patch.object(_mod, "load_config", return_value=_mod.load_config()):
        clients = _mod.build_clients(_make_args())
    cars = clients.moving_cars("MERIDIAN-AZIMUTH")
    if not cars:
        pytest.skip("no MERIDIAN-AZIMUTH cars found")
    vin = cars[0]["vin"]
    ids = clients.current_signal_ids(vin)
    assert isinstance(ids, set)
    assert all(isinstance(x, int) for x in ids)
    assert len(ids) > 0, "expected at least one signal ID for a live car"


# ---------------------------------------------------------------------------
# W-A — GuardReadError for RUNNING task with no fwe-agent container at all
# (mutant: today's code — no fwe-agent override silently skipped → set() returned)
# ---------------------------------------------------------------------------

def test_moving_cars_no_fwe_agent_override_at_all_raises():
    """A RUNNING task with overrides: {} (no containerOverrides) raises GuardReadError.

    W-A: a RUNNING fwe-agent family task with no fwe-agent container override
    cannot have its VIN read; the guard must raise, not silently return an empty set.
    Mutant to catch: today's code (loop exits without raising).
    """
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [], "Count": 0}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/no-override"]}, None)
        # Task is RUNNING but overrides has no containerOverrides
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/no-override",
            "lastStatus": "RUNNING",
            "overrides": {},
        }]}, None)

        with pytest.raises(_mod.GuardReadError, match="fwe-agent"):
            clients.moving_cars("MERIDIAN-AZIMUTH")


def test_moving_cars_only_other_container_no_fwe_agent_raises():
    """A RUNNING task with only vehicle-ecu (no fwe-agent) in containerOverrides raises GuardReadError.

    W-A: a non-roster car on such a task was silently dropped; it must now raise.
    """
    _require_mod()
    clients = _make_clients()
    veh_client = clients._ddb.meta.client
    ecs_client = clients._ecs

    with Stubber(veh_client) as sv, Stubber(ecs_client) as se:
        sv.add_response("scan", {"Items": [], "Count": 0}, None)
        se.add_response("list_tasks", {"taskArns": ["arn:task/only-ecu"]}, None)
        # Only vehicle-ecu container, no fwe-agent at all
        se.add_response("describe_tasks", {"tasks": [{
            "taskArn": "arn:task/only-ecu",
            "lastStatus": "RUNNING",
            "overrides": {"containerOverrides": [
                {
                    "name": "vehicle-ecu",
                    "environment": [{"name": "VEHICLE_NAME", "value": "VIN-ECU"}],
                },
            ]},
        }]}, None)

        with pytest.raises(_mod.GuardReadError, match="fwe-agent"):
            clients.moving_cars("MERIDIAN-AZIMUTH")


# ---------------------------------------------------------------------------
# W-G — build_clients passes profile_name to boto3.Session
# ---------------------------------------------------------------------------

def test_build_clients_passes_profile_to_session():
    """build_clients(args) passes args.profile as profile_name to boto3.Session.

    W-G: when the generator uses --profile X, the guard must use the same account.
    """
    _require_mod()
    import unittest.mock as _mock

    captured_kwargs: list[dict] = []

    def _mock_session(*a, **kw):
        captured_kwargs.append(kw)
        return _mock.MagicMock()

    args = _make_args()
    args.profile = "probe-profile"

    with patch.object(_mod, "load_config", return_value={}), \
         _mock.patch("fwe_manifest_move_guard_clients.boto3.Session", side_effect=_mock_session):
        _mod.build_clients(args)

    assert captured_kwargs, "boto3.Session must have been called"
    assert captured_kwargs[0].get("profile_name") == "probe-profile", (
        f"expected profile_name='probe-profile'; got {captured_kwargs[0]}"
    )

# ---------------------------------------------------------------------------
# T3.4 — signal_groups() exposes the catalog signal_id → signal_group map
# ---------------------------------------------------------------------------

def test_signal_groups_reads_catalog():
    """signal_groups() returns {int(signal_id): signal_group} for every catalog
    row that has both fields; rows missing either are omitted."""
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = [
        {"signal_id": Decimal("45"), "json_field": "BatteryVoltage", "signal_group": "power_comm"},
        {"signal_id": 248, "json_field": "catalyst_temp", "signal_group": "powertrain"},
        {"signal_id": "66", "json_field": "speed", "signal_group": "position"},
        # No signal_group → skipped
        {"signal_id": 999, "json_field": "no_group"},
        # No signal_id → skipped
        {"json_field": "extra", "signal_group": "misc"},
    ]
    groups = clients.signal_groups()
    assert groups == {45: "power_comm", 248: "powertrain", 66: "position"}
    # Keys are plain ints (Decimal and str coerced)
    assert all(isinstance(k, int) and type(k) is int for k in groups)


def test_signal_groups_take_the_primary_rows_group():
    """Review g3d2 W3: an alias row (D10) in another group, scanned first or last, never sets the ID's group
    (305: primary powertrain/MisfireCount, alias Engine/EngineMisfireCount). Mutant: alias filter dropped ->
    the alias row scanned last wins -> FAILs."""
    _require_mod()
    primary = {"signal_id": Decimal("305"), "json_field": "misfire_count", "signal_group": "powertrain"}
    alias = {"signal_id": Decimal("305"), "json_field": "engine_misfire_count", "signal_group": "Engine",
             "alias_of_signal_id": Decimal("305")}
    for order in ([alias, primary], [primary, alias]):
        clients = _make_clients()
        clients._catalog_cache = order
        assert clients.signal_groups() == {305: "powertrain"}, order
    clients = _make_clients()
    clients._catalog_cache = [alias]       # an ID with only alias rows has no group: never exempt
    assert clients.signal_groups() == {}


def test_signal_groups_empty_catalog():
    """signal_groups() returns {} when the catalog is empty."""
    _require_mod()
    clients = _make_clients()
    clients._catalog_cache = []
    assert clients.signal_groups() == {}


def test_signal_groups_dtc_ids_absent():
    """DTC signal IDs 901-909 are never in the catalog (seeded separately), so
    they are absent from signal_groups() output — pinning mutant M26 'exempts
    901-909' in evaluate()."""
    _require_mod()
    clients = _make_clients()
    # The catalog seed never writes a signal_group for IDs 901-909 (they aren't
    # catalog signals). Even a defensive fixture row without signal_group is
    # dropped.
    clients._catalog_cache = [
        {"signal_id": 901, "json_field": "DiagnosticsDTCActive"},
        {"signal_id": 45, "json_field": "BatteryVoltage", "signal_group": "power_comm"},
    ]
    groups = clients.signal_groups()
    assert 901 not in groups
    assert groups == {45: "power_comm"}

# ---------------------------------------------------------------------------
# G15 finding 10 — fresh deploy: the simulation cluster does not exist yet
# ---------------------------------------------------------------------------

def test_running_vins_empty_when_simulation_cluster_absent():
    """phase-seeds runs before phase-services; a missing cluster means no running agents."""
    _require_mod()
    clients = _make_clients()
    with Stubber(clients._ecs) as se:
        se.add_client_error("list_tasks", service_error_code="ClusterNotFoundException",
                            service_message="Cluster not found.")
        assert clients._get_running_vins() == set()


def test_running_vins_other_ecs_errors_still_raise():
    """Only ClusterNotFoundException is treated as 'no tasks'; access errors fail closed."""
    _require_mod()
    clients = _make_clients()
    with Stubber(clients._ecs) as se:
        se.add_client_error("list_tasks", service_error_code="AccessDeniedException",
                            service_message="denied")
        with pytest.raises(Exception) as ei:
            clients._get_running_vins()
    assert "AccessDenied" in str(ei.value)
