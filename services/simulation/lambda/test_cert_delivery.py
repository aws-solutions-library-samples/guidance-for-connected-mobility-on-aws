"""T1.4 — Launcher certificate-delivery contract (RED phase).

Spec: .kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md § D3.

Tests assert the D3 contract for BOTH _start (fwe mode) and _agent_start.
They are intentionally RED until T2.3 implements the new launcher.

Contract:
  1. PEM body and markers absent from every run_task kwarg.
     CERTIFICATE / PRIVATE_KEY names absent from every container override.
  2. CERT_SECRET_ARN and EXPECTED_CERTIFICATE_ID present on the cert-init
     override only.
  3. Every cert-table get_item / scan call carries a ProjectionExpression
     that names none of PLAINTEXT_ROW_FIELDS.
  4. Missing certSecretArn  → 409 certificate_store_out_of_sync, no run_task.
     Mismatched certSecretCertificateId → same.
     No row                 → 400 (existing behaviour).

Run (must be RED until T2.3):
    cd services/simulation/lambda
    ../../../deployment/.venv/bin/python -m pytest -q test_cert_delivery.py
"""

import json
import os
import sys
from unittest.mock import MagicMock, call

import pytest

# ── Environment must be set before the Lambda module is imported ────────────
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402  (env vars must precede import)

# ── Synthetic PEM fixtures – assembled at runtime so the scanner never sees a
#    literal PEM header committed to the repo. The BODY strings are what the
#    no-leakage assertions search for.
_KEY_BODY = "MIIEsimfakekeyvalue"
_CERT_BODY = "MIIDsimfakecertvalue"
_FAKE_PRIVATE_KEY = (
    "-----BEGIN RSA " + f"PRIVATE KEY-----\n{_KEY_BODY}\n-----END RSA PRIVATE KEY-----"
)
_FAKE_CERT_PEM = (
    "-----BEGIN " + f"CERTIFICATE-----\n{_CERT_BODY}\n-----END CERTIFICATE-----"
)

# A row that has been migrated: plaintext present (old shape for transition
# testing) PLUS the new metadata fields.  The launcher must read ONLY metadata
# and must never pass the PEM body to run_task.
_MIGRATED_ROW = {
    "vehicleId": "MRDN0000000000014",
    "vin": "VINTEST0001",
    "thingName": "cms-test-thing",
    "certificateId": "abc1234567890abcdef",
    "certificateArn": "arn:aws:iot:us-west-2:111111111111:cert/abc1234567890abcdef",
    "certSecretArn": (
        "arn:aws:secretsmanager:us-west-2:111111111111:secret:"
        "cms/test/vehicle-cert/MRDN0000000000014-AbCdEf"
    ),
    "certSecretCertificateId": "abc1234567890abcdef",
    # Stale plaintext fields — must NEVER appear in any override.
    "certificatePem": _FAKE_CERT_PEM,
    "privateKey": _FAKE_PRIVATE_KEY,
}

# Fields the spec names as PLAINTEXT_ROW_FIELDS.
PLAINTEXT_ROW_FIELDS = (
    "certificatePem",
    "privateKey",
    "pendingCertificatePem",
    "pendingPrivateKey",
)


# ── Helpers ──────────────────────────────────────────────────────────────────

def _all_run_task_envs(mock_ecs):
    """Return a flat list of (container_name, env_name, env_value) from every
    run_task call ever made on mock_ecs."""
    entries = []
    for c in mock_ecs.run_task.call_args_list:
        overrides = c.kwargs.get("overrides", {})
        for co in overrides.get("containerOverrides", []):
            name = co.get("name", "")
            for e in co.get("environment", []):
                entries.append((name, e["name"], e["value"]))
    return entries


def _serialised_run_task_calls(mock_ecs):
    """Serialise ALL run_task kwargs to a single string for substring search."""
    parts = []
    for c in mock_ecs.run_task.call_args_list:
        parts.append(json.dumps(c.kwargs, default=str))
    return "\n".join(parts)


def _cert_table_calls(mock_ddb):
    """Return all calls made on the cert-table mock object (get_item + scan)."""
    return mock_ddb.get_item.call_args_list + mock_ddb.scan.call_args_list


def _wire_start_fwe(monkeypatch, mock_ecs, cert_row):
    """Wire monkeypatches for a _start call in fwe mode.

    Sets up:
    - fake_ecs so list_tasks → [] (no existing agent), run_task → ARN
    - IoT endpoint stub
    - DDB tables: campaigns (has signal), cert returns cert_row, vehicles names a
      location and fleet-locations has it (a fresh-agent start refuses without one,
      issues/2026-11-11-trip-start-agent-idles-in-new-york/)
    Returns the cert table mock for inspection.
    """
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    mock_ecs.list_tasks.return_value = {"taskArns": []}
    mock_ecs.run_task.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa"}],
        "failures": [],
    }
    mock_ecs.describe_tasks.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-aaa",
                   "containerInstanceArn": "arn:aws:ecs:us-west-2:111:container-instance/cl/ci-bbb"}]
    }
    mock_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"containerInstanceArn": "arn:aws:ecs:us-west-2:111:container-instance/cl/ci-bbb",
                                 "ec2InstanceId": "i-aabbccdd"}]
    }
    mock_ecs.list_container_instances.return_value = {"containerInstanceArns": ["arn:ci"]}
    mock_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"agentConnected": True,
                                 "containerInstanceArn": "arn:ci",
                                 "ec2InstanceId": "i-aabbccdd"}]
    }

    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.test"}
    monkeypatch.setattr(sl, "iot", iot_mock)

    cert_table = MagicMock()
    if cert_row is None:
        cert_table.get_item.return_value = {}
    else:
        cert_table.get_item.return_value = {"Item": cert_row}

    camp_table = MagicMock()
    camp_table.query.return_value = {"Items": [{"status": "RUNNING", "targetArn": "vehicle:VINTEST0001", "signalsToCollect": [1]}]}
    veh_table = located_vehicle_table("-storage-vehicles")
    loc_table = located_vehicle_table("-storage-fleet-locations")

    def _table(name):
        if "vehicle-certificates" in name:
            return cert_table
        if name.endswith("-campaigns"):
            return camp_table
        if name.endswith("-storage-fleet-locations"):
            return loc_table
        return veh_table

    monkeypatch.setattr(sl.ddb, "Table", _table)

    sim_table = MagicMock()
    sim_table.put_item.return_value = {}
    monkeypatch.setattr(sl, "SIM_TABLE", sim_table)

    return cert_table


def _wire_agent_start(monkeypatch, mock_ecs, cert_row):
    """Wire monkeypatches for a _agent_start call.

    The vehicle row names a location and the location has coordinates, because
    _agent_start refuses a start without one when the request carries none
    (issues/2026-11-04-hand-started-agent-idles-in-new-york/).

    Returns the cert table mock for inspection.
    """
    monkeypatch.setattr(sl, "ecs", mock_ecs)
    mock_ecs.list_tasks.return_value = {"taskArns": []}
    mock_ecs.run_task.return_value = {
        "tasks": [{"taskArn": "arn:aws:ecs:us-west-2:111:task/cl/agent-bbb"}],
    }
    mock_ecs.list_container_instances.return_value = {"containerInstanceArns": ["arn:ci"]}
    mock_ecs.describe_container_instances.return_value = {
        "containerInstances": [{"agentConnected": True,
                                 "containerInstanceArn": "arn:ci",
                                 "ec2InstanceId": "i-aabbccdd"}]
    }

    iot_mock = MagicMock()
    iot_mock.describe_endpoint.return_value = {"endpointAddress": "ep.iot.test"}
    monkeypatch.setattr(sl, "iot", iot_mock)

    cert_table = MagicMock()
    if cert_row is None:
        cert_table.get_item.return_value = {}
        cert_table.scan.return_value = {"Items": []}
    else:
        cert_table.get_item.return_value = {"Item": cert_row}

    def _table(name):
        if "vehicle-certificates" in name:
            return cert_table
        if name.endswith("-storage-vehicles") or name.endswith("-storage-fleet-locations"):
            return located_vehicle_table(name)
        return MagicMock()

    monkeypatch.setattr(sl.ddb, "Table", _table)
    return cert_table


# A vehicle row that names a location, and that location's row. _agent_start reads them
# when the request carries no coordinates (issues/2026-11-04-hand-started-agent-idles-in-new-york/).
LOCATED_VEHICLE = {"fleetId": "fleet-test", "locationId": "loc-test"}
TEST_LOCATION = {"latitude": 45.49, "longitude": -122.66}


def located_vehicle_table(name, vehicle=None):
    """Stub for cms-*-storage-vehicles (LOCATED_VEHICLE merged into `vehicle`) or
    cms-*-storage-fleet-locations (TEST_LOCATION)."""
    table = MagicMock()
    if name.endswith("-storage-fleet-locations"):
        table.get_item.return_value = {"Item": dict(TEST_LOCATION)}
    else:
        table.get_item.return_value = {"Item": {**(vehicle or {}), **LOCATED_VEHICLE}}
    return table


# ═══════════════════════════════════════════════════════════════════════════
# 1.  PEM body / CERTIFICATE / PRIVATE_KEY names absent from run_task kwargs
# ═══════════════════════════════════════════════════════════════════════════

class TestNoPemInOverrides:
    """Item 1 of T1.4: no PEM body, no CERTIFICATE / PRIVATE_KEY names in any
    run_task call for either launch path."""

    def test_start_fwe_pem_body_absent_from_run_task(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        # A launch, so the absence checks below look at real run_task calls: a refusal
        # would pass them vacuously (review c1 of issue 2026-11-11-trip-start-agent-idles-in-new-york).
        assert resp["statusCode"] == 200, resp
        assert mock_ecs.run_task.called
        serialised = _serialised_run_task_calls(mock_ecs)
        assert _KEY_BODY not in serialised, (
            "Private key body must not appear in any run_task kwarg"
        )
        assert _CERT_BODY not in serialised, (
            "Certificate PEM body must not appear in any run_task kwarg"
        )

    def test_start_fwe_cert_env_name_absent(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })
        assert resp["statusCode"] == 200, resp  # a refusal would pass the checks below vacuously

        env_entries = _all_run_task_envs(mock_ecs)
        cred_names = {name for (_, name, _) in env_entries}
        assert "CERTIFICATE" not in cred_names, (
            "CERTIFICATE env var must not appear in any container override"
        )
        assert "PRIVATE_KEY" not in cred_names, (
            "PRIVATE_KEY env var must not appear in any container override"
        )

    def test_agent_start_pem_body_absent_from_run_task(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._agent_start({
            "vin": "VINTEST0001",
            "vehicleId": "MRDN0000000000014",
        })

        serialised = _serialised_run_task_calls(mock_ecs)
        assert _KEY_BODY not in serialised, (
            "Private key body must not appear in any run_task kwarg (_agent_start)"
        )
        assert _CERT_BODY not in serialised, (
            "Certificate PEM body must not appear in any run_task kwarg (_agent_start)"
        )

    def test_agent_start_cert_env_name_absent(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, _MIGRATED_ROW)

        sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        env_entries = _all_run_task_envs(mock_ecs)
        cred_names = {name for (_, name, _) in env_entries}
        assert "CERTIFICATE" not in cred_names
        assert "PRIVATE_KEY" not in cred_names


# ═══════════════════════════════════════════════════════════════════════════
# 2.  CERT_SECRET_ARN / EXPECTED_CERTIFICATE_ID on cert-init override only
# ═══════════════════════════════════════════════════════════════════════════

class TestCertInitOverrideOnly:
    """Item 2 of T1.4."""

    def _cert_init_env(self, mock_ecs):
        """Return env entries for the cert-init container override from the
        first run_task call."""
        overrides = mock_ecs.run_task.call_args_list[0].kwargs.get("overrides", {})
        for co in overrides.get("containerOverrides", []):
            if co.get("name") == "cert-init":
                return {e["name"]: e["value"] for e in co.get("environment", [])}
        return None

    def _non_cert_init_envs(self, mock_ecs):
        """Return all env entries NOT from cert-init."""
        entries = {}
        for c in mock_ecs.run_task.call_args_list:
            overrides = c.kwargs.get("overrides", {})
            for co in overrides.get("containerOverrides", []):
                if co.get("name") != "cert-init":
                    for e in co.get("environment", []):
                        entries[e["name"]] = e["value"]
        return entries

    def test_start_fwe_cert_init_has_secret_arn(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        assert resp["statusCode"] == 200, (
            f"Expected 200 for a fully-migrated row; got {resp['statusCode']}"
        )
        ci_env = self._cert_init_env(mock_ecs)
        assert ci_env is not None, "cert-init container must be present in the first run_task override"
        assert "CERT_SECRET_ARN" in ci_env, "cert-init must carry CERT_SECRET_ARN"
        assert ci_env["CERT_SECRET_ARN"] == _MIGRATED_ROW["certSecretArn"]

        assert "EXPECTED_CERTIFICATE_ID" in ci_env, "cert-init must carry EXPECTED_CERTIFICATE_ID"
        assert ci_env["EXPECTED_CERTIFICATE_ID"] == _MIGRATED_ROW["certificateId"]

    def test_start_fwe_secret_credentials_only_on_cert_init(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, _MIGRATED_ROW)

        sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        others = self._non_cert_init_envs(mock_ecs)
        assert "CERT_SECRET_ARN" not in others, (
            "CERT_SECRET_ARN must not appear on any container other than cert-init"
        )
        assert "EXPECTED_CERTIFICATE_ID" not in others, (
            "EXPECTED_CERTIFICATE_ID must not appear on any container other than cert-init"
        )

    def test_agent_start_cert_init_has_secret_arn(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        assert resp["statusCode"] == 200, (
            f"Expected 200 for a fully-migrated row; got {resp['statusCode']}"
        )
        ci_env = self._cert_init_env(mock_ecs)
        assert ci_env is not None, "cert-init must be present in the run_task override"
        assert "CERT_SECRET_ARN" in ci_env
        assert ci_env["CERT_SECRET_ARN"] == _MIGRATED_ROW["certSecretArn"]
        assert "EXPECTED_CERTIFICATE_ID" in ci_env
        assert ci_env["EXPECTED_CERTIFICATE_ID"] == _MIGRATED_ROW["certificateId"]

    def test_agent_start_secret_credentials_only_on_cert_init(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, _MIGRATED_ROW)

        sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        others = self._non_cert_init_envs(mock_ecs)
        assert "CERT_SECRET_ARN" not in others
        assert "EXPECTED_CERTIFICATE_ID" not in others


# ═══════════════════════════════════════════════════════════════════════════
# 3.  ProjectionExpression on every cert-table DDB call
# ═══════════════════════════════════════════════════════════════════════════

class TestProjectionExpressionExcludesPlaintext:
    """Item 3 of T1.4: every get_item / scan call on the cert table must
    carry a ProjectionExpression that names none of PLAINTEXT_ROW_FIELDS."""

    def _assert_no_plaintext_in_projection(self, cert_table):
        """Inspect all get_item and scan calls and fail if any reads a plaintext field."""
        all_calls = (
            list(cert_table.get_item.call_args_list)
            + list(cert_table.scan.call_args_list)
        )
        assert all_calls, "Expected at least one DDB call on the cert table"
        for c in all_calls:
            kwargs = c.kwargs if c.kwargs else (c.args[0] if c.args else {})
            projection = kwargs.get("ProjectionExpression", "")
            assert projection, (
                f"DDB call missing ProjectionExpression: {c}"
            )
            for field in PLAINTEXT_ROW_FIELDS:
                assert field not in projection, (
                    f"PLAINTEXT field '{field}' must not be in ProjectionExpression; "
                    f"got: {projection!r}"
                )

    def test_start_fwe_projection_excludes_plaintext(self, monkeypatch):
        mock_ecs = MagicMock()
        cert_table = _wire_start_fwe(monkeypatch, mock_ecs, _MIGRATED_ROW)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })
        assert resp["statusCode"] == 200, resp

        self._assert_no_plaintext_in_projection(cert_table)

    def test_agent_start_projection_excludes_plaintext(self, monkeypatch):
        mock_ecs = MagicMock()
        cert_table = _wire_agent_start(monkeypatch, mock_ecs, _MIGRATED_ROW)

        sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        self._assert_no_plaintext_in_projection(cert_table)


# ═══════════════════════════════════════════════════════════════════════════
# 4.  409 / 400 fail-closed paths
# ═══════════════════════════════════════════════════════════════════════════

class TestFailClosed:
    """Item 4 of T1.4: missing / mismatched certSecret* → 409; no row → 400."""

    def test_start_fwe_missing_cert_secret_arn_returns_409(self, monkeypatch):
        row_no_secret = {k: v for k, v in _MIGRATED_ROW.items()
                         if k != "certSecretArn" and k != "certSecretCertificateId"}
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, row_no_secret)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "certificate_store_out_of_sync"
        mock_ecs.run_task.assert_not_called()

    def test_start_fwe_mismatched_cert_secret_certificate_id_returns_409(self, monkeypatch):
        row_mismatch = {**_MIGRATED_ROW, "certSecretCertificateId": "wrong-cert-id"}
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, row_mismatch)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "certificate_store_out_of_sync"
        mock_ecs.run_task.assert_not_called()

    def test_start_fwe_no_row_returns_400(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_start_fwe(monkeypatch, mock_ecs, None)

        resp = sl._start({
            "mode": "fwe",
            "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}],
        })

        assert resp["statusCode"] == 400
        mock_ecs.run_task.assert_not_called()

    def test_agent_start_missing_cert_secret_arn_returns_409(self, monkeypatch):
        row_no_secret = {k: v for k, v in _MIGRATED_ROW.items()
                         if k != "certSecretArn" and k != "certSecretCertificateId"}
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, row_no_secret)

        resp = sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "certificate_store_out_of_sync"
        mock_ecs.run_task.assert_not_called()

    def test_agent_start_mismatched_cert_secret_certificate_id_returns_409(self, monkeypatch):
        row_mismatch = {**_MIGRATED_ROW, "certSecretCertificateId": "wrong-cert-id"}
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, row_mismatch)

        resp = sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "certificate_store_out_of_sync"
        mock_ecs.run_task.assert_not_called()

    def test_agent_start_no_row_returns_400(self, monkeypatch):
        mock_ecs = MagicMock()
        _wire_agent_start(monkeypatch, mock_ecs, None)

        resp = sl._agent_start({"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"})

        assert resp["statusCode"] == 400
        mock_ecs.run_task.assert_not_called()
