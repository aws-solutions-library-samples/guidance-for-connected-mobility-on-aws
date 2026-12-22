# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""POST /api/v1/vehicles/{vehicleId}/certificate and vehicle_cert_provision.

Spec: .kiro/specs/2026-10-09-provision-vehicle-certificate/spec.md.

The behaviour cases live in ``provision_cert_moto_cases.py`` and run on moto with the real
boto3, so this file runs them in a child pytest process: other main_api test files put a
MagicMock in ``sys.modules['boto3']``, which moto can't work with. The child gets no AWS
credentials or profile from this process.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "provision_cert_moto_cases.py")
sys.path.insert(0, HANDLER_DIR)

# The cases file defines this many tests; a child run that collects fewer is broken.
MIN_CASES = 91


def test_provisioning_cases_pass_on_moto_in_a_child_process():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", CASES],
        cwd=HANDLER_DIR, env=env, capture_output=True, text=True, timeout=900,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out[-8000:]
    summary = [line for line in proc.stdout.splitlines() if line.strip()][-1]
    passed = re.search(r"(\d+) passed", summary)
    assert passed and int(passed.group(1)) >= MIN_CASES, summary
    assert not re.search(r"skipped|error|failed|xfail|xpass", summary), summary


def _import_index():
    sys.modules.setdefault("boto3", mock.MagicMock())
    sys.modules.setdefault("cache_client", mock.MagicMock())
    sys.modules.setdefault("event_catalog_helper", mock.MagicMock())
    os.environ.setdefault("AWS_REGION", "us-east-1")
    import index  # noqa: PLC0415
    return index


def test_onboard_data_sources_match_the_handlers_classification():
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    index = _import_index()
    onboard = {ds for ds in index._VALID_DATA_SOURCES if not index._is_cloud_telemetry(ds)}
    assert vcp.ONBOARD_DATA_SOURCES == onboard
    assert all(index._classify_vehicle({"dataSource": ds}) == "onboard" for ds in onboard)


def test_claim_lease_outlasts_any_lambda_invocation():
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    assert vcp.CLAIM_LEASE_SECONDS >= 900  # Lambda's hard maximum run time


def test_main_api_timeout_is_inside_the_attempt_deadline():
    """Security review S7: the route's writer takes no checkpoints because main_api's
    timeout is far inside the claim lease; pin that against the stack's setting."""
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    repo = HANDLER_DIR
    for _ in range(8):
        repo = os.path.dirname(repo)
        if os.path.isfile(os.path.join(repo, "deployment", "stacks", "ui_stack.py")):
            break
    src = open(os.path.join(repo, "deployment", "stacks", "ui_stack.py"), encoding="utf-8").read()
    start = src.index("fleet_api_kwargs = {")
    block = src[start:src.index('"FleetAPIFunction"', start)]  # main_api's function kwargs
    timeouts = re.findall(r"'timeout': Duration\.seconds\((\d+)\)", block)
    assert len(timeouts) == 1, timeouts
    seconds = int(timeouts[0])
    assert seconds <= vcp.CLAIM_LEASE_SECONDS - vcp.LEASE_MARGIN_SECONDS


# ── Retire CMS-FLEET-MODEL: a car on a non-ACTIVE model is refused (spec D2, M24) ──────────
# Spec .kiro/specs/2026-12-07-retire-cms-fleet-model/spec.md § D2: provisioning loads the
# car's EXISTING model too and refuses 409 model_manifest_not_active unless it is ACTIVE
# (and, for an onboard car, has a decoderManifestRef). Today resolve_model_manifest returns
# None as soon as the vehicle names a model, without loading it (review W1), so these fail.
# The loader is the real ``make_model_manifest_loader`` (highest ACTIVE version, None when
# every row is non-ACTIVE) over an in-memory table; today it is simply never called.

import pytest  # noqa: E402

_RETIRE_VIN = "1MRDNTEST00000042"
_RETIRE_VEHICLE_ID = "MRDN0000000000042"
_RETIRE_MODEL = "CMS-FLEET-MODEL"


class _ModelTable:
    """Model-manifest table: ``scan`` honours ``sk = :sk`` like the real filter."""

    def __init__(self, rows):
        self.rows = rows
        self.scans = 0

    def scan(self, **kwargs):
        self.scans += 1
        sk = (kwargs.get("ExpressionAttributeValues") or {}).get(":sk")
        return {"Items": [dict(r) for r in self.rows if sk is None or r.get("sk") == sk]}


def _model_rows(status_by_version, name=_RETIRE_MODEL, ref="meridian-sirocco-v1"):
    return [{"pk": "MODEL", "sk": f"MODEL#{name}", "modelManifestName": name,
             "modelManifestVersion": str(v), "status": s, "decoderManifestRef": ref}
            for v, s in status_by_version.items()]


def _vehicle(data_source, model=_RETIRE_MODEL):
    return {"vehicleId": _RETIRE_VEHICLE_ID, "vin": _RETIRE_VIN, "dataSource": data_source,
            "modelManifestName": model, "modelManifestVersion": "1"}


def _not_found(op):
    from botocore.exceptions import ClientError  # noqa: PLC0415
    return ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "nf"}}, op)


def _flow_mocks(vehicle):
    vehicles = mock.MagicMock()
    vehicles.get_item.return_value = {"Item": dict(vehicle)}
    certs = mock.MagicMock()
    certs.get_item.return_value = {}
    iot = mock.MagicMock()
    iot.list_things.return_value = {"things": []}
    # No thing and no secret yet, so the only reason left to refuse is the model.
    iot.describe_thing.side_effect = _not_found("DescribeThing")
    sm = mock.MagicMock()
    sm.describe_secret.side_effect = _not_found("DescribeSecret")
    issue = mock.MagicMock()
    return vehicles, certs, iot, sm, issue


_WRITE_PREFIXES = ("create_", "attach_", "update_", "delete_", "put_", "register_", "detach_")

# (dataSource, allow_cloud_telemetry) → require_decoder True (onboard) / False (cloud-telemetry).
_PATHS = [pytest.param("vehicle-telemetry", False, id="onboard-require_decoder"),
          pytest.param("cloud-telemetry", True, id="cloud-telemetry-no-decoder")]
_NON_ACTIVE = [pytest.param({1: "RETIRED"}, "RETIRED", id="retired-only"),
               pytest.param({1: "RETIRED", 2: "RETIRED"}, "RETIRED", id="retired-two-versions"),
               pytest.param({1: "DRAFT"}, "DRAFT", id="draft-only")]


@pytest.mark.parametrize("statuses,status", _NON_ACTIVE)
@pytest.mark.parametrize("require_decoder", [True, False])
def test_resolve_refuses_existing_model_that_is_not_active(statuses, status, require_decoder):
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    loader = vcp.make_model_manifest_loader(_ModelTable(_model_rows(statuses)))
    try:
        result = vcp.resolve_model_manifest(_vehicle("vehicle-telemetry"), None, loader,
                                            require_decoder=require_decoder)
    except vcp.ProvisionError as refusal:
        assert refusal.status in (400, 409), refusal.status
        assert refusal.reason == "model_manifest_not_active", refusal.reason
        assert _RETIRE_MODEL in str(refusal)
        return
    pytest.fail(f"a car on a {status}-only model was not refused (returned {result!r})")


@pytest.mark.parametrize("require_decoder", [True, False])
def test_resolve_accepts_existing_active_model(require_decoder):
    """Control: an ACTIVE model with a decoderManifestRef provisions (passes today too)."""
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    loader = vcp.make_model_manifest_loader(
        _ModelTable(_model_rows({1: "RETIRED", 2: "ACTIVE"}, name="MERIDIAN-SIROCCO")))
    vcp.resolve_model_manifest(_vehicle("vehicle-telemetry", model="MERIDIAN-SIROCCO"), None,
                               loader, require_decoder=require_decoder)


def test_resolve_refuses_existing_onboard_model_without_decoder_ref():
    """D2: an onboard car's existing ACTIVE model must also carry a decoderManifestRef."""
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    rows = _model_rows({1: "ACTIVE"}, ref="")
    loader = vcp.make_model_manifest_loader(_ModelTable(rows))
    with pytest.raises(vcp.ProvisionError) as refusal:
        vcp.resolve_model_manifest(_vehicle("vehicle-telemetry"), None, loader, require_decoder=True)
    assert refusal.value.status in (400, 409)


@pytest.mark.parametrize("statuses,status", _NON_ACTIVE)
@pytest.mark.parametrize("data_source,allow_cloud", _PATHS)
def test_provision_refuses_non_active_model_with_no_writes(statuses, status, data_source, allow_cloud):
    import vehicle_cert_provision as vcp  # noqa: PLC0415
    vehicle = _vehicle(data_source)
    vehicles, certs, iot, sm, issue = _flow_mocks(vehicle)
    loader = vcp.make_model_manifest_loader(_ModelTable(_model_rows(statuses)))
    outcome = None
    try:
        outcome = vcp.provision_vehicle_certificate(
            iot=iot, sm=sm, vehicles_table=vehicles, cert_table=certs, stage="staging",
            vehicle_id=_RETIRE_VEHICLE_ID, issue=issue, load_model_manifest=loader,
            allow_cloud_telemetry=allow_cloud, now=lambda: 1_800_000_000, log=lambda *a, **k: None)
    except Exception as exc:  # noqa: BLE001 - the assertion below names what was raised
        outcome = exc
    assert isinstance(outcome, vcp.ProvisionError), (
        f"a car on a {status}-only model must be refused before any write; got {outcome!r}")
    assert outcome.reason == "model_manifest_not_active", outcome.reason
    assert outcome.status in (400, 409)
    issue.assert_not_called()
    vehicles.update_item.assert_not_called()
    certs.put_item.assert_not_called()
    writes = [c[0] for c in iot.method_calls if c[0].startswith(_WRITE_PREFIXES)]
    assert writes == [], writes
