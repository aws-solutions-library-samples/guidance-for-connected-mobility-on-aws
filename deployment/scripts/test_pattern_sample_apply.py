# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for ``deployment/scripts/pattern_sample_apply.py`` (spec D10, task 4.2c).

Covers apply_plan and cleanup, plus mutant-killing assertions and fixes for
C1, W1, W2, W3 review findings.

Mutants tested:

All AWS calls use moto 5; no real AWS resources are accessed.

Run::

    cd ~/cms-wt-sovd-reads
    .venv/bin/python -m pytest deployment/scripts/test_pattern_sample_apply.py -q
"""

from __future__ import annotations

import json
import os
import sys
import tempfile

import boto3
import pytest
from moto import mock_aws

# ── Path setup ────────────────────────────────────────────────────────────────

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), "."))

if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import pattern_sample_apply as _mod  # noqa: E402

# ── Constants ─────────────────────────────────────────────────────────────────

STAGE = "test"
REGION = "us-west-2"

# Valid 17-char VINs matching ^[A-HJ-NPR-Z0-9]{17}$ (no I/O/Q).
VIN_A = "AAAAAAAAAAAAAAAA1"   # affected
VIN_C = "CCCCCCCCCCCCCCCC1"   # control

CERT_A = "cert-aaaa-1111"
CERT_A2 = "cert-aaaa-2222"   # a different cert (simulates re-mint after us)

FS_A = {
    "setBy": "pattern-sample-online",
    "requestId": "req-aaa-111",
    "ecus": {},
}

FS_OTHER = {
    "setBy": "some-other-script",
    "requestId": "req-aaa-111",   # same requestId, different setBy
    "ecus": {},
}


# ── AWS credential isolation ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _aws_creds(monkeypatch):
    for k in list(os.environ):
        if k.startswith("AWS_"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


# ── Moto table factories ──────────────────────────────────────────────────────

def _make_vehicles_table(ddb):
    return ddb.create_table(
        TableName=f"cms-{STAGE}-storage-vehicles",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


def _make_certs_table(ddb):
    return ddb.create_table(
        TableName=f"cms-{STAGE}-storage-vehicle-certificates",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )


# ── Fake callables ────────────────────────────────────────────────────────────

def _fake_invoke_ok(calls: list | None = None):
    """Return invoke_sim that records all calls and returns 200 with scope=vehicle.

    W1 fix: stop requires scope='vehicle' for 2xx; this fake returns it so
    cleanup stop operations succeed in tests that don't intentionally test stop failure.
    """
    def invoke_sim(path, body):
        if calls is not None:
            calls.append({"path": path, "body": body})
        return 200, {"scope": "vehicle"}
    return invoke_sim


def _fake_invoke_start_fail(calls: list | None = None):
    """invoke_sim that returns 200/vehicle for stop but fails on start."""
    def invoke_sim(path, body):
        if calls is not None:
            calls.append({"path": path, "body": body})
        if "agent/start" in path:
            return 500, {"error": "simulated failure"}
        return 200, {"scope": "vehicle"}
    return invoke_sim


def _fake_invoke_start_ok_stop_ok(calls: list | None = None):
    """Stateful invoke: returns 200/vehicle for all calls."""
    return _fake_invoke_ok(calls)


def _fake_provision(cert_id: str, calls: list | None = None, check_manifest_path: str | None = None):
    """Return provision that records calls and optionally checks manifest for intent."""
    def provision(vin):
        if check_manifest_path:
            with open(check_manifest_path) as f:
                data = json.load(f)
            intents = [
                e for e in data.get("log", [])
                if e.get("vin") == vin and e.get("op") == "mint" and e.get("step") == "intent"
            ]
            assert intents, (
                f"mutant-5: provision({vin!r}) called but mint intent not yet in manifest"
            )
        if calls is not None:
            calls.append(vin)
        return cert_id
    return provision


def _fake_retire(calls: list | None = None):
    """Return retire that records calls."""
    def retire(vehicle_id, vin):
        if calls is not None:
            calls.append({"vehicle_id": vehicle_id, "vin": vin})
    return retire


# ── Manifest path fixture ─────────────────────────────────────────────────────

@pytest.fixture
def manifest_path(tmp_path):
    """A manifest path OUTSIDE /tmp (uses a tempfile.mkdtemp via tmp_path alias)."""
    # pytest's tmp_path is under /private/var/folders or similar on macOS, NOT /tmp
    # We confirm this is not /tmp-based.
    real = os.path.realpath(str(tmp_path))
    for blocked in ("/tmp", "/private/tmp"):
        assert not (real == blocked or real.startswith(blocked + os.sep)), (
            f"pytest tmp_path resolved under {blocked} — cannot use for manifest tests"
        )
    return str(tmp_path / "manifest.json")


# ── Helper: build a minimal plan ─────────────────────────────────────────────

def _plan(*, with_affected=True, with_control=True,
          mint_cert=True, fault_state=None, start_agent=True):
    cars = []
    if with_affected:
        cars.append({
            "vin": VIN_A,
            "role": "affected",
            "mint_certificate": mint_cert,
            "fault_codes": ["P1AB"],
            "fault_state": fault_state if fault_state is not False else None,
            "start_agent": start_agent,
        })
    if with_control:
        cars.append({
            "vin": VIN_C,
            "role": "control",
            "mint_certificate": False,
            "fault_codes": [],
            "fault_state": None,
            "start_agent": start_agent,
        })
    return {"cars": cars}


# ── Happy-path tests ──────────────────────────────────────────────────────────

class TestApplyPlanHappy:
    @mock_aws
    def test_full_plan_writes_manifest_and_starts_agents(self, manifest_path):
        """Happy path: affected car gets cert + faultState + start; control gets start only."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        invoke_calls: list = []
        provision_calls: list = []

        result = _mod.apply_plan(
            _plan(fault_state=FS_A),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(invoke_calls),
            provision=_fake_provision(CERT_A, provision_calls),
            log=lambda *a: None,
        )

        assert result["status"] == "done"
        assert os.path.exists(manifest_path)

        # cert was provisioned for affected only
        assert provision_calls == [VIN_A]

        # two agent/start calls
        starts = [c for c in invoke_calls if "agent/start" in c["path"]]
        assert len(starts) == 2
        for s in starts:
            assert "vehicleId" in s["body"]
            assert s["body"]["vin"] == s["body"]["vehicleId"]

        # manifest has done entries for affected
        log = json.load(open(manifest_path))["log"]
        done_ops = {e["op"] for e in log if e["step"] == "done" and e["vin"] == VIN_A}
        assert done_ops == {"mint", "fault_state", "start"}

        # faultState is in vehicles table
        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        item = tbl.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert item["faultState"]["setBy"] == "pattern-sample-online"

    @mock_aws
    def test_manifest_created_with_mode_0600(self, manifest_path):
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        _mod.apply_plan(
            _plan(mint_cert=False, fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        mode = oct(os.stat(manifest_path).st_mode & 0o777)
        assert mode == "0o600", f"Expected 0o600, got {mode}"

    @mock_aws
    def test_manifest_refuses_existing_path(self, manifest_path):
        """O_EXCL: apply_plan must refuse if manifest already exists."""
        # create a file first
        with open(manifest_path, "w") as f:
            f.write("{}")

        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        with pytest.raises(FileExistsError):
            _mod.apply_plan(
                _plan(mint_cert=False),
                session=session,
                stage=STAGE,
                manifest_path=manifest_path,
                invoke_sim=_fake_invoke_ok(),
                provision=_fake_provision(CERT_A),
                log=lambda *a: None,
            )

    @mock_aws
    def test_manifest_records_run_id(self, manifest_path):
        """apply_plan records run_id in the manifest header."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        _mod.apply_plan(
            _plan(mint_cert=False, fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            run_id="psso-test-run-id",
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        data = json.load(open(manifest_path))
        assert data["run_id"] == "psso-test-run-id"


class TestCleanupHappy:
    @mock_aws
    def test_cleanup_stops_agents_in_reverse_order(self, manifest_path):
        """cleanup must stop agents in reverse order (last started first)."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        invoke_calls: list = []

        # apply succeeds → then cleanup manually
        _mod.apply_plan(
            _plan(mint_cert=False, fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(invoke_calls),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        stop_calls: list = []
        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(stop_calls),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        assert result["status"] == "done"
        stops = [c for c in stop_calls if "agent/stop" in c["path"]]
        assert len(stops) == 2
        # reverse order: last started (VIN_C) stopped first
        vins_stopped = [s["body"]["vehicleId"] for s in stops]
        assert vins_stopped == [VIN_C, VIN_A]

    @mock_aws
    def test_cleanup_removes_fault_state(self, manifest_path):
        """cleanup must REMOVE faultState for the affected car."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # apply first to populate the manifest and the DDB table
        _mod.apply_plan(
            _plan(fault_state=FS_A, mint_cert=False),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        assert tbl.get_item(Key={"vehicleId": VIN_A})["Item"].get("faultState") is not None

        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        item = tbl.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert "faultState" not in item, "cleanup should have removed faultState"

    @mock_aws
    def test_cleanup_retires_minted_certificate(self, manifest_path):
        """cleanup must call retire when manifest minted the cert and IDs match."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)

        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})

        _mod.apply_plan(
            _plan(mint_cert=False, fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        # Manually inject a mint_done entry into the manifest (since mint_cert=False above)
        data = json.load(open(manifest_path))
        data["log"].insert(0, {
            "vin": VIN_A, "role": "affected",
            "op": "mint", "step": "intent",
        })
        data["log"].insert(1, {
            "vin": VIN_A, "role": "affected",
            "op": "mint", "step": "done",
            "certificateId": CERT_A,
        })
        with open(manifest_path, "w") as f:
            json.dump(data, f)

        retire_calls: list = []
        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        assert len(retire_calls) == 1
        assert retire_calls[0]["vehicle_id"] == VIN_A

    @mock_aws
    def test_cleanup_idempotent_missing_manifest(self, manifest_path):
        """cleanup returns 'nothing' when the manifest does not exist."""
        session = boto3.Session(region_name=REGION)
        result = _mod.cleanup(
            manifest_path,  # file does not exist
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(),
            log=lambda *a: None,
        )
        assert result["status"] == "nothing"

    @mock_aws
    def test_cleanup_fills_default_invoke_sim(self, manifest_path):
        """C1: cleanup fills a default invoke_sim when None is passed (like retire)."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # Create a manifest with only a fault_state done entry (no start/mint).
        # Cleanup without invoke_sim should not raise.
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "fault_state",
                     "step": "intent", "requestId": "req-1"},
                    {"vin": VIN_A, "role": "affected", "op": "fault_state",
                     "step": "done", "requestId": "req-1"},
                ],
            }, f)

        # Pass invoke_sim=None — cleanup should fill the default.
        # Since this only has fault_state (no start), the default invoke_sim is never called.
        # We just verify no TypeError is raised.
        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=None,  # let cleanup fill the default
            retire=_fake_retire(),
            log=lambda *a: None,
        )
        # The fault_state REMOVE may not succeed (item doesn't exist) but no crash.
        assert "status" in result


# ── Mutant-killing tests ──────────────────────────────────────────────────────

class TestMutant1FaultStateSetBy:
    """mutant-1: cleanup must NOT remove faultState whose setBy belongs to another script."""

    @mock_aws
    def test_does_not_remove_fault_state_with_different_set_by(self, manifest_path):
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        # Vehicle has faultState written by another script (same requestId, different setBy)
        tbl.put_item(Item={"vehicleId": VIN_A, "faultState": FS_OTHER})

        # Inject a manifest that claims we wrote fault_state with that requestId
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "fault_state", "step": "intent",
                     "requestId": "req-aaa-111"},
                    {"vin": VIN_A, "role": "affected", "op": "fault_state", "step": "done",
                     "requestId": "req-aaa-111"},
                ],
            }, f)

        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        # faultState must still be present (not ours to remove)
        item = tbl.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert "faultState" in item, (
            "mutant-1: cleanup removed a faultState belonging to another script"
        )
        assert item["faultState"]["setBy"] == "some-other-script"


class TestMutant2NeverRetireUnownedCert:
    """mutant-2: cleanup must NOT retire a cert whose ID doesn't match the manifest's record."""

    @mock_aws
    def test_does_not_retire_when_cert_id_changed(self, manifest_path):
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)

        # Current cert row has a different ID from what the manifest recorded
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A2})

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "intent"},
                    # We minted CERT_A, but the cert row now has CERT_A2
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "done",
                     "certificateId": CERT_A},
                ],
            }, f)

        retire_calls: list = []
        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        assert retire_calls == [], (
            "mutant-2: cleanup retired a cert whose ID doesn't match the manifest's record"
        )

    @mock_aws
    def test_does_not_retire_when_no_cert_row(self, manifest_path):
        """No cert row at all (already retired) → skip."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)   # table exists but no row for VIN_A

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "done",
                     "certificateId": CERT_A},
                ],
            }, f)

        retire_calls: list = []
        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        assert retire_calls == [], "mutant-2: should not retire when cert row is absent"


class TestMutant3StopAlwaysPassesVehicleId:
    """mutant-3: agent/stop body must always contain vehicleId."""

    @mock_aws
    def test_stop_body_contains_vehicle_id(self, manifest_path):
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done",
                     "response": {}},
                    {"vin": VIN_C, "role": "control", "op": "start", "step": "done",
                     "response": {}},
                ],
            }, f)

        stop_calls: list = []
        _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(stop_calls),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        stops = [c for c in stop_calls if "agent/stop" in c["path"]]
        assert stops, "No stop calls recorded"
        for s in stops:
            assert "vehicleId" in s["body"], (
                f"mutant-3: vehicleId missing from agent/stop body: {s['body']}"
            )
            assert s["body"]["vehicleId"], "vehicleId must be non-empty"

    @mock_aws
    def test_stop_scope_cluster_is_error(self, manifest_path):
        """If stop returns scope=cluster, cleanup must treat it as an error."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done",
                     "response": {}},
                ],
            }, f)

        def _cluster_stop(path, body):
            return 200, {"scope": "cluster", "stopped": 99}

        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_cluster_stop,
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        # errors list must contain the cluster-stop failure
        assert result["errors"], "scope=cluster stop should produce an error entry"
        assert any("cluster" in e for e in result["errors"])

    @mock_aws
    def test_stop_404_is_error_and_200_vehicle_is_ok(self, manifest_path):
        """W1: 404 means unknown vehicle (error); 200/scope=vehicle is OK; 503 is error."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)
        # (status, scope, want_error)
        for status, scope, want_error in (
            (503, "vehicle", True),   # 5xx error regardless of scope
            (404, "vehicle", True),   # W1: 404 = unknown vehicle, is an error
            (200, "vehicle", False),  # 2xx + scope=vehicle → OK
            (200, "", True),          # W1: 2xx but scope != "vehicle" → error
        ):
            with open(manifest_path, "w") as f:
                json.dump({"stage": STAGE, "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done",
                     "response": {}}]}, f)
            result = _mod.cleanup(
                manifest_path, session=session, stage=STAGE,
                invoke_sim=lambda path, body, s=status, sc=scope: (s, {"scope": sc}),
                retire=_fake_retire(), log=lambda *a: None,
            )
            assert bool(result["errors"]) is want_error, (
                f"status={status} scope={scope!r}: expected errors={want_error}, got {result['errors']}"
            )


class TestMutant4TmpPathRefused:
    """mutant-4: apply_plan must refuse a manifest path under /tmp."""

    def test_tmp_path_raises_value_error(self):
        session = boto3.Session(region_name=REGION)
        with pytest.raises(ValueError, match="temporary directory"):
            _mod.apply_plan(
                _plan(),
                session=session,
                stage=STAGE,
                manifest_path="/tmp/evil_manifest.json",
                invoke_sim=_fake_invoke_ok(),
                provision=_fake_provision(CERT_A),
                log=lambda *a: None,
            )

    def test_symlink_to_tmp_refused(self, tmp_path):
        """A symlink that resolves to /tmp must also be refused."""
        link = str(tmp_path / "link_to_tmp")
        try:
            os.symlink("/tmp", link)
        except OSError:
            pytest.skip("cannot create symlink in this environment")
        path = link + "/manifest.json"
        session = boto3.Session(region_name=REGION)
        with pytest.raises(ValueError, match="temporary directory"):
            _mod.apply_plan(
                _plan(),
                session=session,
                stage=STAGE,
                manifest_path=path,
                invoke_sim=_fake_invoke_ok(),
                provision=_fake_provision(CERT_A),
                log=lambda *a: None,
            )


class TestMutant5IntentBeforeWrite:
    """mutant-5: each intent must be recorded in the manifest before the actual write."""

    @mock_aws
    def test_mint_intent_recorded_before_provision_called(self, manifest_path):
        """provision is called only after the mint intent entry exists in the manifest."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # provision fake asserts the intent is already in the manifest when it runs
        provision = _fake_provision(CERT_A, check_manifest_path=manifest_path)

        # This call will raise AssertionError inside provision if intent was not written first
        _mod.apply_plan(
            _plan(fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=provision,
            log=lambda *a: None,
        )
        # If we reach here without AssertionError, the intent ordering is correct.

    @mock_aws
    def test_fault_state_intent_in_manifest_before_ddb_write(self, manifest_path):
        """The fault_state intent must exist in the manifest before DDB update_item runs."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        intent_seen_before_write = []

        # Wrap session.resource to intercept the DDB write
        real_resource = session.resource

        def patched_resource(svc, **kw):
            res = real_resource(svc, **kw)
            if svc != "dynamodb":
                return res

            class _PatchedTable:
                def __init__(self, name):
                    self._tbl = res.Table(name)
                    self._name = name

                def __getattr__(self, attr):
                    return getattr(self._tbl, attr)

                def update_item(self, **kwargs):
                    # At the moment DDB update_item is called, check the manifest
                    if "storage-vehicles" in self._name:
                        with open(manifest_path) as mf:
                            data = json.load(mf)
                        intents = [
                            e for e in data.get("log", [])
                            if e.get("op") == "fault_state" and e.get("step") == "intent"
                        ]
                        intent_seen_before_write.append(bool(intents))
                    return self._tbl.update_item(**kwargs)

            class _PatchedDDB:
                def Table(self, name):
                    return _PatchedTable(name)

                def __getattr__(self, attr):
                    return getattr(res, attr)

            return _PatchedDDB()

        session.resource = patched_resource  # type: ignore[method-assign]

        _mod.apply_plan(
            _plan(fault_state=FS_A, mint_cert=False),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        assert intent_seen_before_write, "DDB write for faultState was never called"
        assert all(intent_seen_before_write), (
            "mutant-5: faultState written before its intent was recorded in the manifest"
        )

    @mock_aws
    def test_start_intent_in_manifest_before_invoke(self, manifest_path):
        """The start intent must exist in the manifest before invoke_sim is called for start."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        intent_seen = []

        def _checking_invoke(path, body):
            if "agent/start" in path:
                vin = body.get("vin", "")
                with open(manifest_path) as mf:
                    data = json.load(mf)
                intents = [
                    e for e in data.get("log", [])
                    if e.get("vin") == vin and e.get("op") == "start"
                    and e.get("step") == "intent"
                ]
                intent_seen.append(bool(intents))
            return 200, {}

        _mod.apply_plan(
            _plan(mint_cert=False, fault_state=None),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_checking_invoke,
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        assert intent_seen, "agent/start was never called"
        assert all(intent_seen), (
            "mutant-5: agent/start invoked before its intent was recorded in the manifest"
        )


class TestMutant6FaultStateCondition:
    """mutant-6: faultState must be written with attribute_not_exists(faultState) condition."""

    @mock_aws
    def test_existing_fault_state_raises(self, manifest_path):
        """apply_plan must fail if the vehicle already has a faultState."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # Pre-populate faultState
        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        tbl.put_item(Item={"vehicleId": VIN_A, "faultState": FS_OTHER})

        with pytest.raises(Exception):
            _mod.apply_plan(
                _plan(fault_state=FS_A, mint_cert=False),
                session=session,
                stage=STAGE,
                manifest_path=manifest_path,
                invoke_sim=_fake_invoke_ok(),
                provision=_fake_provision(CERT_A),
                log=lambda *a: None,
            )

        # faultState must NOT have been overwritten by our value
        item = tbl.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert item["faultState"]["setBy"] == "some-other-script", (
            "mutant-6: faultState overwritten without attribute_not_exists condition"
        )

    @mock_aws
    def test_no_fault_state_writes_successfully(self, manifest_path):
        """When no faultState exists, the conditional write should succeed."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        _mod.apply_plan(
            _plan(fault_state=FS_A, mint_cert=False, with_control=False),
            session=session,
            stage=STAGE,
            manifest_path=manifest_path,
            invoke_sim=_fake_invoke_ok(),
            provision=_fake_provision(CERT_A),
            log=lambda *a: None,
        )

        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        item = tbl.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert item["faultState"]["setBy"] == "pattern-sample-online"


class TestMutant7CleanupOnFailedStart:
    """mutant-7: cleanup must run from finally when agent/start fails."""

    @mock_aws
    def test_cleanup_runs_after_failed_start(self, manifest_path):
        """When agent/start fails, cleanup must undo prior done entries.

        Stop returns 200/scope=vehicle (agent never ran; _agent_stop answers 200/vehicle
        with stopped:0 when no agent runs).  faultState is removed; cert is retired.
        """
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})

        invoke_calls: list = []

        def _start_fails(path, body):
            invoke_calls.append({"path": path, "body": body})
            if "agent/start" in path:
                return 503, {"error": "capacity"}
            # stop: return scope=vehicle (agent never ran; already-stopped answer)
            return 200, {"scope": "vehicle"}

        provision_calls: list = []

        with pytest.raises(RuntimeError, match="503"):
            _mod.apply_plan(
                _plan(fault_state=FS_A, mint_cert=True, with_control=False),
                session=session,
                stage=STAGE,
                manifest_path=manifest_path,
                invoke_sim=_start_fails,
                provision=_fake_provision(CERT_A, provision_calls),
                log=lambda *a: None,
            )

        # apply_plan must have called cleanup which removed faultState
        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        item = tbl.get_item(Key={"vehicleId": VIN_A}).get("Item") or {}
        assert "faultState" not in item, (
            "mutant-7: cleanup did not run; faultState still present after failed start"
        )

    @mock_aws
    def test_cleanup_runs_after_provision_failure(self, manifest_path):
        """When provision raises, cleanup must still be attempted."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        def _failing_provision(vin):
            raise RuntimeError("simulated provision failure")

        cleanup_called = []

        real_cleanup = _mod.cleanup

        def _tracking_cleanup(mp, **kw):
            cleanup_called.append(True)
            return real_cleanup(mp, **kw)

        import unittest.mock as _mock
        with _mock.patch.object(_mod, "cleanup", side_effect=_tracking_cleanup):
            with pytest.raises(RuntimeError, match="provision"):
                _mod.apply_plan(
                    _plan(mint_cert=True, fault_state=None),
                    session=session,
                    stage=STAGE,
                    manifest_path=manifest_path,
                    invoke_sim=_fake_invoke_ok(),
                    provision=_failing_provision,
                    log=lambda *a: None,
                )

        assert cleanup_called, (
            "mutant-7: cleanup was not called after provision failure"
        )


# ── W1: Lambda FunctionError / missing statusCode ─────────────────────────────

class TestW1LambdaInvokeErrors:
    """W1: a Lambda FunctionError or a payload without statusCode is an error."""

    @mock_aws
    def test_function_error_is_error(self, manifest_path):
        """A Lambda FunctionError response must be treated as an invoke error."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        def _function_error_invoke(path, body):
            # Simulate a Lambda FunctionError response (no statusCode in payload)
            raise RuntimeError("Lambda FunctionError (Unhandled): agent/start")

        # We test _default_invoke_sim's handling indirectly by verifying that
        # an invoke_sim that raises propagates to apply_plan correctly.
        with pytest.raises(RuntimeError, match="FunctionError"):
            _mod.apply_plan(
                _plan(mint_cert=False, fault_state=None, with_control=False),
                session=session,
                stage=STAGE,
                manifest_path=manifest_path,
                invoke_sim=_function_error_invoke,
                provision=_fake_provision(CERT_A),
                log=lambda *a: None,
            )

    def test_default_invoke_sim_raises_on_function_error(self, monkeypatch):
        """_default_invoke_sim raises RuntimeError when Lambda returns FunctionError."""
        import json as _json

        class _FakeLambdaClient:
            def invoke(self, **kwargs):
                return {
                    "FunctionError": "Unhandled",
                    "Payload": type("P", (), {"read": lambda s: _json.dumps({}).encode()})(),
                }

        class _FakeSession:
            def client(self, svc, **kw):
                return _FakeLambdaClient()

        invoke_sim = _mod._default_invoke_sim(_FakeSession(), "test")
        with pytest.raises(RuntimeError, match="FunctionError"):
            invoke_sim("/api/simulation/agent/start", {})

    def test_default_invoke_sim_raises_on_missing_status_code(self, monkeypatch):
        """_default_invoke_sim raises RuntimeError when Lambda payload has no statusCode."""
        import json as _json

        class _FakeLambdaClient:
            def invoke(self, **kwargs):
                # No FunctionError, but payload has no statusCode
                return {
                    "Payload": type("P", (), {
                        "read": lambda s: _json.dumps({"message": "crashed"}).encode()
                    })(),
                }

        class _FakeSession:
            def client(self, svc, **kw):
                return _FakeLambdaClient()

        invoke_sim = _mod._default_invoke_sim(_FakeSession(), "test")
        with pytest.raises(RuntimeError, match="statusCode"):
            invoke_sim("/api/simulation/agent/start", {})


# ── W2: cleanup undoes intent entries ─────────────────────────────────────────

class TestW2IntentEntries:
    """W2: cleanup undoes intent entries that have no corresponding done entry."""

    @mock_aws
    def test_start_intent_no_done_causes_stop_attempt(self, manifest_path):
        """A start intent with no done: cleanup must attempt a vehicle-scoped stop."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # Manifest has only a start intent (crash before done was logged)
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "intent"},
                ],
            }, f)

        stop_calls: list = []
        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(stop_calls),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        stops = [c for c in stop_calls if "agent/stop" in c["path"]]
        assert len(stops) == 1, (
            "W2: start intent with no done should trigger a stop attempt"
        )
        assert stops[0]["body"]["vehicleId"] == VIN_A

    @mock_aws
    def test_fault_state_intent_no_done_causes_remove(self, manifest_path):
        """A fault_state intent with no done: cleanup attempts the conditional REMOVE."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # Pre-populate faultState (write may have landed before the crash)
        tbl = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        tbl.put_item(Item={"vehicleId": VIN_A, "faultState": FS_A})

        # Manifest has only a fault_state intent (no done)
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "fault_state",
                     "step": "intent", "requestId": "req-aaa-111"},
                ],
            }, f)

        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(),
            log=lambda *a: None,
        )

        # faultState should be removed (the write landed, intent cleanup removed it)
        item = tbl.get_item(Key={"vehicleId": VIN_A}).get("Item") or {}
        assert "faultState" not in item, (
            "W2: fault_state intent with no done should trigger conditional REMOVE"
        )

    @mock_aws
    def test_mint_intent_no_done_is_reported_not_retired(self, manifest_path):
        """W2: a mint intent with no done is reported; cert is NOT retired (no cert id)."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "intent"},
                    # No done entry — cert may or may not have been minted
                ],
            }, f)

        log_messages: list[str] = []
        retire_calls: list = []
        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(retire_calls),
            log=lambda *a: log_messages.append(str(a)),
        )

        # Must NOT call retire (no certificateId in intent entry)
        assert retire_calls == [], "W2: retire must not be called for a mint intent with no done"
        # Must emit a warning message
        assert any("intent" in m and VIN_A in m for m in log_messages), (
            "W2: mint intent without done should produce a warning log message"
        )

    @mock_aws
    def test_base_exception_triggers_cleanup(self, manifest_path):
        """W2: apply_plan runs cleanup even when a BaseException (like Ctrl-C) occurs."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # Simulate a KeyboardInterrupt during the start
        def _keyboard_interrupt_on_start(path, body):
            if "agent/start" in path:
                raise KeyboardInterrupt("simulated Ctrl-C")
            return 200, {"scope": "vehicle"}

        cleanup_called = []

        real_cleanup = _mod.cleanup

        def _tracking_cleanup(mp, **kw):
            cleanup_called.append(True)
            return real_cleanup(mp, **kw)

        import unittest.mock as _mock
        with _mock.patch.object(_mod, "cleanup", side_effect=_tracking_cleanup):
            with pytest.raises(KeyboardInterrupt):
                _mod.apply_plan(
                    _plan(mint_cert=False, fault_state=None, with_control=False),
                    session=session,
                    stage=STAGE,
                    manifest_path=manifest_path,
                    invoke_sim=_keyboard_interrupt_on_start,
                    provision=_fake_provision(CERT_A),
                    log=lambda *a: None,
                )

        assert cleanup_called, (
            "W2: cleanup was not called after KeyboardInterrupt (BaseException)"
        )


# ── W3: manifest validation ───────────────────────────────────────────────────

class TestW3ManifestValidation:
    """W3: validate every manifest entry before any call; refuse if malformed."""

    @mock_aws
    def test_invalid_vin_refuses_whole_manifest(self, manifest_path):
        """An invalid VIN in any manifest entry causes cleanup to refuse immediately."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        _make_certs_table(ddb)

        # One valid entry, one entry with an invalid VIN
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done"},
                    {"vin": "INVALID_VIN!", "role": "affected", "op": "start", "step": "done"},
                ],
            }, f)

        stop_calls: list = []
        with pytest.raises(ValueError, match="VIN"):
            _mod.cleanup(
                manifest_path,
                session=session,
                stage=STAGE,
                invoke_sim=_fake_invoke_ok(stop_calls),
                retire=_fake_retire(),
                log=lambda *a: None,
            )

        # No stop calls should have been made (refused before any call)
        assert stop_calls == [], "W3: no calls should be made when manifest is malformed"

    @mock_aws
    def test_invalid_op_refuses_whole_manifest(self, manifest_path):
        """An invalid op in any manifest entry causes cleanup to refuse."""
        session = boto3.Session(region_name=REGION)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "hack_drop_table",
                     "step": "done"},
                ],
            }, f)

        with pytest.raises(ValueError, match="op"):
            _mod.cleanup(
                manifest_path,
                session=session,
                stage=STAGE,
                invoke_sim=_fake_invoke_ok(),
                retire=_fake_retire(),
                log=lambda *a: None,
            )

    @mock_aws
    def test_invalid_step_refuses_whole_manifest(self, manifest_path):
        """An invalid step in any manifest entry causes cleanup to refuse."""
        session = boto3.Session(region_name=REGION)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start",
                     "step": "partial"},
                ],
            }, f)

        with pytest.raises(ValueError, match="step"):
            _mod.cleanup(
                manifest_path,
                session=session,
                stage=STAGE,
                invoke_sim=_fake_invoke_ok(),
                retire=_fake_retire(),
                log=lambda *a: None,
            )


class TestW3StageMismatch:
    """W3: cleanup refuses when manifest's recorded stage differs from --stage arg."""

    @mock_aws
    def test_stage_mismatch_raises_value_error(self, manifest_path):
        """Manifest says 'prod' but caller passes stage='staging' → ValueError."""
        session = boto3.Session(region_name=REGION)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": "prod",
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done"},
                ],
            }, f)

        with pytest.raises(ValueError, match="stage"):
            _mod.cleanup(
                manifest_path,
                session=session,
                stage="staging",  # does NOT match manifest's "prod"
                invoke_sim=_fake_invoke_ok(),
                retire=_fake_retire(),
                log=lambda *a: None,
            )

    @mock_aws
    def test_matching_stage_proceeds(self, manifest_path):
        """Manifest's stage matches the caller's stage → proceeds normally."""
        session = boto3.Session(region_name=REGION)

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done"},
                ],
            }, f)

        # Should NOT raise
        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,  # matches the manifest
            invoke_sim=_fake_invoke_ok(),
            retire=_fake_retire(),
            log=lambda *a: None,
        )
        assert "status" in result


# ── C1: Stop failure → no cert retire ────────────────────────────────────────

class TestC1StopFailureNoRetire:
    """C1: cleanup must NOT retire a car's cert when that car's agent stop failed."""

    @mock_aws
    def test_stop_failure_prevents_cert_retire(self, manifest_path):
        """If stop fails (non-2xx), the cert retire for that VIN is skipped."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})

        # Manifest: start done → mint done (stop will fail, cert should not be retired)
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "done",
                     "certificateId": CERT_A},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done",
                     "response": {}},
                ],
            }, f)

        retire_calls: list = []

        def _stop_fails(path, body):
            if "agent/stop" in path:
                return 500, {"error": "internal error"}
            return 200, {"scope": "vehicle"}

        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_stop_fails,
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        # Stop failed → cert retire must be skipped
        assert retire_calls == [], (
            "C1: cert must NOT be retired when that car's agent stop failed"
        )
        # errors should contain the stop failure AND the skipped-retire message
        assert result["status"] == "partial"
        assert any("stop" in e.lower() or "agent" in e.lower() for e in result["errors"]), (
            "C1: stop failure should be in errors list"
        )

    @mock_aws
    def test_stop_success_allows_cert_retire(self, manifest_path):
        """If stop succeeds, the cert retire proceeds normally."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})

        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "done",
                     "certificateId": CERT_A},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done",
                     "response": {}},
                ],
            }, f)

        retire_calls: list = []

        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_fake_invoke_ok(),  # stop returns 200/scope=vehicle → success
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        # Stop succeeded → cert retire should happen
        assert len(retire_calls) == 1, (
            "C1: cert should be retired when agent stop succeeded"
        )
        assert retire_calls[0]["vehicle_id"] == VIN_A

    @mock_aws
    def test_stop_failure_one_car_does_not_block_other_car_retire(self, manifest_path):
        """C1: stop failure for VIN_A must NOT prevent cert retire for VIN_C."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        _make_vehicles_table(ddb)
        cert_tbl = _make_certs_table(ddb)
        cert_tbl.put_item(Item={"vehicleId": VIN_A, "certificateId": CERT_A})
        cert_tbl.put_item(Item={"vehicleId": VIN_C, "certificateId": CERT_A2})

        CERT_C = CERT_A2  # VIN_C uses CERT_A2
        with open(manifest_path, "w") as f:
            json.dump({
                "stage": STAGE,
                "log": [
                    # VIN_A: mint done + start done (stop will fail)
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "mint", "step": "done",
                     "certificateId": CERT_A},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "intent"},
                    {"vin": VIN_A, "role": "affected", "op": "start", "step": "done"},
                    # VIN_C: mint done + start done (stop will succeed)
                    {"vin": VIN_C, "role": "control", "op": "mint", "step": "intent"},
                    {"vin": VIN_C, "role": "control", "op": "mint", "step": "done",
                     "certificateId": CERT_C},
                    {"vin": VIN_C, "role": "control", "op": "start", "step": "intent"},
                    {"vin": VIN_C, "role": "control", "op": "start", "step": "done"},
                ],
            }, f)

        retire_calls: list = []

        def _selective_stop(path, body):
            if "agent/stop" in path:
                vin = body.get("vehicleId", "")
                if vin == VIN_A:
                    return 500, {"error": "internal error"}
                return 200, {"scope": "vehicle"}
            return 200, {"scope": "vehicle"}

        result = _mod.cleanup(
            manifest_path,
            session=session,
            stage=STAGE,
            invoke_sim=_selective_stop,
            retire=_fake_retire(retire_calls),
            log=lambda *a: None,
        )

        # VIN_A's cert: stop failed → NOT retired
        assert VIN_A not in [r["vehicle_id"] for r in retire_calls], (
            "C1: VIN_A cert must not be retired when its stop failed"
        )
        # VIN_C's cert: stop succeeded → retired
        assert VIN_C in [r["vehicle_id"] for r in retire_calls], (
            "C1: VIN_C cert should be retired since its stop succeeded"
        )


# ── Review g4 c2 W1: cleanup removes only the faultState this run wrote ───────
#   Mutants: the REMOVE ignores requestId (b2); the fault_state intent carries no
#   requestId (n12). The run-id mutant (n30) is pinned in test_pattern_sample_online.py.

class TestG4C2RunScopedFaultState:
    @mock_aws
    def test_same_setby_other_request_id_is_not_removed(self, manifest_path):
        """Run 1's cleanup leaves run 2's faultState on the same car."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        vt = _make_vehicles_table(ddb)
        _make_certs_table(ddb)
        run2 = {"setBy": "pattern-sample-online", "requestId": "psso-run-2", "ecus": {}}
        vt.put_item(Item={"vehicleId": VIN_A, "faultState": run2})
        with open(manifest_path, "w") as f:
            json.dump({"stage": STAGE, "log": [
                {"vin": VIN_A, "role": "affected", "op": "fault_state", "step": "done",
                 "requestId": "psso-run-1"}]}, f)
        _mod.cleanup(manifest_path, session=session, stage=STAGE,
                     invoke_sim=_fake_invoke_ok(), retire=_fake_retire(), log=lambda *a: None)
        item = vt.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert item.get("faultState") == run2

    @mock_aws
    def test_crash_after_fault_state_write_before_done_is_undone(self, manifest_path, monkeypatch):
        """A write that landed without its done entry is removed by the finally cleanup."""
        session = boto3.Session(region_name=REGION)
        ddb = session.resource("dynamodb")
        vt = _make_vehicles_table(ddb)
        _make_certs_table(ddb)
        vt.put_item(Item={"vehicleId": VIN_A})
        fs = {"setBy": "pattern-sample-online", "requestId": "psso-run-1", "ecus": {},
              "eventIds": [], "setAt": "2026-11-11T07:00:00+00:00"}
        real_append = _mod._append_log

        def crashing_append(path, entry):
            if entry.get("op") == "fault_state" and entry.get("step") == "done":
                # Precondition: the write landed before the crash (review g4 c3 S2).
                assert vt.get_item(Key={"vehicleId": VIN_A})["Item"].get("faultState") == fs
                raise KeyboardInterrupt("operator pressed Ctrl-C")
            return real_append(path, entry)

        monkeypatch.setattr(_mod, "_append_log", crashing_append)
        with pytest.raises(KeyboardInterrupt):
            _mod.apply_plan(_plan(with_control=False, mint_cert=False, fault_state=fs),
                            session=session, stage=STAGE, manifest_path=manifest_path,
                            run_id="psso-run-1", invoke_sim=_fake_invoke_ok(),
                            provision=_fake_provision(CERT_A), log=lambda *a: None)
        item = vt.get_item(Key={"vehicleId": VIN_A})["Item"]
        assert "faultState" not in item, "the landed faultState must be removed by cleanup"
