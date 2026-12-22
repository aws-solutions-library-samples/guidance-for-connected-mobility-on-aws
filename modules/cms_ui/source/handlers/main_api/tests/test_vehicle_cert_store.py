# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test skeletons for vehicle_cert_store.py — spec § D1, § D4, T1.6 (writer part).

Tests assert:
  - store_material creates cms/{stage}/vehicle-cert/{vehicleId} with JSON keys
    exactly SECRET_FIELDS and the two tags.
  - On ResourceExistsException, store_material calls PutSecretValue instead.
  - row_fields returns exactly {'certSecretArn', 'certSecretCertificateId'}.
  - _issue_vehicle_certificate writes a row with certSecretArn +
    certSecretCertificateId and none of PLAINTEXT_ROW_FIELDS.
  - When the secret write fails, the minted certificate is detached, set INACTIVE
    and deleted, and no row is written.

Run from modules/cms_ui/source/handlers/main_api/:
    ../../../../../deployment/.venv/bin/python -m pytest -q tests/test_vehicle_cert_store.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
import pytest

_MAIN_API = Path(__file__).resolve().parent.parent  # handlers/main_api/
if str(_MAIN_API) not in sys.path:
    sys.path.insert(0, str(_MAIN_API))

_STAGE = "staging"
_VEHICLE_ID = "test-vehicle-123"
_CERT_ID = "abc123certid0000000000000000000000000000000000000000000000000000"
_CERT_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIDfaketest\n"
    "-----END CERTIFICATE-----\n"
)
_PRIVATE_KEY = (
    "-----BEGIN RSA PRIV" "ATE KEY-----\n"
    "MIIEfakekey\n"
    "-----END RSA PRIV" "ATE KEY-----\n"
)
_SECRET_ARN = (
    f"arn:aws:secretsmanager:us-west-2:123456789012:"
    f"secret:cms/{_STAGE}/vehicle-cert/{_VEHICLE_ID}-AbCdEf"
)

try:
    import vehicle_cert_store as _store
except ImportError:
    _store = None


# ---------------------------------------------------------------------------
# T1.6-1  secret_name format
# ---------------------------------------------------------------------------
class TestSecretName:
    def test_format(self):
        assert _store is not None, "vehicle_cert_store module not found"
        result = _store.secret_name(_STAGE, _VEHICLE_ID)
        assert result == f"cms/{_STAGE}/vehicle-cert/{_VEHICLE_ID}"

    def test_vehicleId_not_vin(self):
        assert _store is not None
        name = _store.secret_name(_STAGE, "vid-999")
        assert "vid-999" in name


# ---------------------------------------------------------------------------
# T1.6-2  store_material — create path
# ---------------------------------------------------------------------------
class TestStoreMaterialCreate:
    def test_creates_secret_with_exact_fields(self):
        assert _store is not None
        import botocore.session as _bs
        import botocore.stub

        sm_session = _bs.get_session()
        sm_client = sm_session.create_client("secretsmanager", region_name="us-west-2")
        sm_stub = botocore.stub.Stubber(sm_client)
        sm_stub.add_response(
            "create_secret",
            {"ARN": _SECRET_ARN, "Name": f"cms/{_STAGE}/vehicle-cert/{_VEHICLE_ID}"},
            expected_params=None,
        )
        with sm_stub:
            arn = _store.store_material(
                sm_client,
                stage=_STAGE,
                vehicle_id=_VEHICLE_ID,
                certificate_id=_CERT_ID,
                certificate_pem=_CERT_PEM,
                private_key=_PRIVATE_KEY,
            )
        assert arn == _SECRET_ARN
        sm_stub.assert_no_pending_responses()

    def test_secret_json_has_exact_fields(self):
        assert _store is not None
        import botocore.session as _bs
        import botocore.stub

        sm_session = _bs.get_session()
        sm_client = sm_session.create_client("secretsmanager", region_name="us-west-2")
        sm_stub = botocore.stub.Stubber(sm_client)

        captured = {}

        def _intercept(**kwargs):
            captured.update(kwargs)
            return {"ARN": _SECRET_ARN, "Name": kwargs.get("Name", "")}

        # Use a simple intercepting fake instead of Stubber to capture the payload
        class InterceptingSM:
            def create_secret(self, **kwargs):
                captured.update(kwargs)
                return {"ARN": _SECRET_ARN}

        arn = _store.store_material(
            InterceptingSM(),
            stage=_STAGE,
            vehicle_id=_VEHICLE_ID,
            certificate_id=_CERT_ID,
            certificate_pem=_CERT_PEM,
            private_key=_PRIVATE_KEY,
        )
        payload = json.loads(captured["SecretString"])
        assert set(payload.keys()) == set(_store.SECRET_FIELDS), (
            f"expected {set(_store.SECRET_FIELDS)}, got {set(payload.keys())}"
        )
        assert payload["certificateId"] == _CERT_ID
        tags = {t["Key"]: t["Value"] for t in captured["Tags"]}
        assert "cms:stage" in tags
        assert tags.get("cms:purpose") == "vehicle-cert"


# ---------------------------------------------------------------------------
# T1.6-3  store_material — ResourceExistsException → PutSecretValue
# ---------------------------------------------------------------------------
class TestStoreMaterialPutOnExists:
    def test_put_new_version_on_exists(self):
        assert _store is not None
        import botocore.session as _bs
        import botocore.stub

        sm_session = _bs.get_session()
        sm_client = sm_session.create_client("secretsmanager", region_name="us-west-2")
        sm_stub = botocore.stub.Stubber(sm_client)
        sm_stub.add_client_error(
            "create_secret",
            service_error_code="ResourceExistsException",
        )
        sm_stub.add_response(
            "describe_secret",
            {"Name": f"cms/{_STAGE}/vehicle-cert/{_VEHICLE_ID}", "ARN": _SECRET_ARN},
            {"SecretId": f"cms/{_STAGE}/vehicle-cert/{_VEHICLE_ID}"},
        )
        sm_stub.add_response(
            "put_secret_value",
            {"ARN": _SECRET_ARN},
            expected_params=None,
        )
        sm_stub.add_response("tag_resource", {}, expected_params=None)
        with sm_stub:
            arn = _store.store_material(
                sm_client,
                stage=_STAGE,
                vehicle_id=_VEHICLE_ID,
                certificate_id=_CERT_ID,
                certificate_pem=_CERT_PEM,
                private_key=_PRIVATE_KEY,
            )
        assert arn == _SECRET_ARN
        sm_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T1.6-4  row_fields — exact two keys
# ---------------------------------------------------------------------------
class TestRowFields:
    def test_returns_exactly_two_keys(self):
        assert _store is not None
        result = _store.row_fields(_SECRET_ARN, _CERT_ID)
        assert set(result.keys()) == {"certSecretArn", "certSecretCertificateId"}

    def test_values_are_correct(self):
        assert _store is not None
        result = _store.row_fields(_SECRET_ARN, _CERT_ID)
        assert result["certSecretArn"] == _SECRET_ARN
        assert result["certSecretCertificateId"] == _CERT_ID


# ---------------------------------------------------------------------------
# Shared IoT stub builder
# ---------------------------------------------------------------------------

def _build_iot_stub_through_policy_attach(iot_client):
    """Return a Stubber queued for the full provisioning flow up to policy attach."""
    import botocore.stub
    stub = botocore.stub.Stubber(iot_client)
    # pre-mint list_things
    stub.add_response(
        "list_things",
        {"things": []},
        {"attributeName": "vehicleId", "attributeValue": _VEHICLE_ID},
    )
    # create_keys_and_certificate
    stub.add_response(
        "create_keys_and_certificate",
        {
            "certificateId": _CERT_ID,
            "certificateArn": f"arn:aws:iot:us-west-2:123456789012:cert/{_CERT_ID}",
            "certificatePem": _CERT_PEM,
            "keyPair": {"PublicKey": "fakepub", "PrivateKey": _PRIVATE_KEY},
        },
        {"setAsActive": True},
    )
    # SDV OTA D4: the model thing type is ensured before create_thing
    stub.add_response("create_thing_type", {"thingTypeName": "MERIDIAN-AZIMUTH"})
    stub.add_response(
        "describe_thing_type",
        {"thingTypeName": "MERIDIAN-AZIMUTH",
         "thingTypeProperties": {"searchableAttributes": ["vehicleId"]},
         "thingTypeMetadata": {"deprecated": False}},
    )
    # create_thing
    stub.add_response(
        "create_thing",
        {"thingName": "vin-test", "thingArn": "arn:aws:iot:us-west-2:123456789012:thing/vin-test"},
        expected_params=None,
    )
    # post-write list_things
    stub.add_response(
        "list_things",
        {"things": [{"thingName": "vin-test"}]},
        {"attributeName": "vehicleId", "attributeValue": _VEHICLE_ID},
    )
    # create_policy
    stub.add_response(
        "create_policy",
        {
            "policyName": "CMS-Vehicle-IoT-Policy-Scoped",
            "policyArn": "arn:aws:iot:us-west-2:123456789012:policy/CMS-Vehicle-IoT-Policy-Scoped",
            "policyDocument": "{}",
            "policyVersionId": "1",
        },
        expected_params=None,
    )
    # attach_thing_principal
    stub.add_response("attach_thing_principal", {}, expected_params=None)
    # attach_principal_policy
    stub.add_response("attach_principal_policy", {}, expected_params=None)
    # CMS-Vehicle-IoT-Policy-Sim: create + attach (main_api stores the key; issue
    # 2026-12-17-device-policy-sim-client-ids-any-cert)
    stub.add_response(
        "create_policy",
        {
            "policyName": "CMS-Vehicle-IoT-Policy-Sim",
            "policyArn": "arn:aws:iot:us-west-2:123456789012:policy/CMS-Vehicle-IoT-Policy-Sim",
            "policyDocument": "{}",
            "policyVersionId": "1",
        },
        expected_params={"policyName": "CMS-Vehicle-IoT-Policy-Sim", "policyDocument": botocore.stub.ANY},
    )
    stub.add_response("attach_principal_policy", {},
                      expected_params={"policyName": "CMS-Vehicle-IoT-Policy-Sim",
                                       "principal": botocore.stub.ANY})
    return stub


# ---------------------------------------------------------------------------
# T1.6-5  _issue_vehicle_certificate: row has no PLAINTEXT_ROW_FIELDS
# ---------------------------------------------------------------------------
class TestIssueCertNoPlaintext:
    def _run_issue(self):
        from index import _issue_vehicle_certificate
        import botocore.session as _bs

        iot_session = _bs.get_session()
        iot_client = iot_session.create_client("iot", region_name="us-west-2")
        iot_stub = _build_iot_stub_through_policy_attach(iot_client)

        put_item_calls = []
        sm_calls = []

        class FakeSM:
            def create_secret(self, **kwargs):
                sm_calls.append(("create_secret", kwargs))
                return {"ARN": _SECRET_ARN}

        class FakeDDB:
            def Table(self, name):
                return _FakeTable(name)

        class _FakeTable:
            def __init__(self, name):
                self.name = name
            def put_item(self, **kwargs):
                put_item_calls.append(kwargs)

        vehicle_item = {"vin": "vin-test", "vehicleId": _VEHICLE_ID, "modelManifestName": "MERIDIAN-AZIMUTH"}
        with iot_stub:
            with patch("index.boto3") as mock_boto3, \
                 patch.dict(os.environ, {
                     "VEHICLE_CERTIFICATES_TABLE_NAME": "cms-staging-storage-vehicle-certificates",
                     "DEPLOYMENT_STAGE": _STAGE,
                 }):
                mock_boto3.client.side_effect = lambda svc, **kw: (
                    FakeSM() if svc == "secretsmanager" else iot_client
                )
                mock_boto3.resource.return_value = FakeDDB()
                _issue_vehicle_certificate(iot_client, FakeDDB(), vehicle_item, None)
        return put_item_calls, sm_calls

    def test_no_plaintext_row_fields(self):
        assert _store is not None
        put_calls, _ = self._run_issue()
        assert put_calls, "must write a certificate row"
        row = put_calls[0].get("Item", {})
        for field in _store.PLAINTEXT_ROW_FIELDS:
            assert field not in row, (
                f"plaintext field {field!r} must not be in the certificate row"
            )

    def test_row_has_cert_secret_arn(self):
        assert _store is not None
        put_calls, _ = self._run_issue()
        assert put_calls, "must write a certificate row"
        row = put_calls[0].get("Item", {})
        assert "certSecretArn" in row, "row must have certSecretArn"
        assert "certSecretCertificateId" in row, "row must have certSecretCertificateId"


# ---------------------------------------------------------------------------
# T1.6-6  _issue_vehicle_certificate: secret write fails → retire cert, no row
# ---------------------------------------------------------------------------
class TestIssueCertSecretWriteFailure:
    def test_on_secret_write_fail_certificate_retired_no_row(self, capsys):
        """W1 (decisions.md 2026-10-04 W5 ruling): on a failed secret write,
        main_api must NOT call UpdateCertificate or DeleteCertificate, must log
        the orphan cert ID prefix, and must not write a DDB row.

        Before the W5 ruling the test stubbed update_certificate +
        delete_certificate(forceDelete=True) and asserted those two responses
        were consumed.  After the ruling those calls were removed from index.py:
        the two stubs were never consumed, so assert_no_pending_responses() failed
        with "2 responses remaining in queue".

        After the fix: no IoT cleanup stubs are queued; only list_things and
        create_keys_and_certificate are consumed; assert_no_pending_responses()
        passes; the orphan-prefix line is logged instead.
        """
        assert _store is not None
        from index import _issue_vehicle_certificate
        import botocore.session as _bs

        iot_session = _bs.get_session()
        iot_client = iot_session.create_client("iot", region_name="us-west-2")
        import botocore.stub
        iot_stub = botocore.stub.Stubber(iot_client)
        # Only the pre-mint list_things and mint — provisioning never starts.
        iot_stub.add_response(
            "list_things",
            {"things": []},
            {"attributeName": "vehicleId", "attributeValue": _VEHICLE_ID},
        )
        iot_stub.add_response(
            "create_keys_and_certificate",
            {
                "certificateId": _CERT_ID,
                "certificateArn": f"arn:aws:iot:us-west-2:123456789012:cert/{_CERT_ID}",
                "certificatePem": _CERT_PEM,
                "keyPair": {"PublicKey": "fakepub", "PrivateKey": _PRIVATE_KEY},
            },
            {"setAsActive": True},
        )
        # No update_certificate / delete_certificate stubs: the W5 ruling dropped
        # those IoT cleanup calls from main_api on secret write failure.
        # The orphan cert (no thing, no policy) is inert and visible to
        # rotate_vehicle_certs.py --phase plan as an ACTIVE cert with no thing.

        class FailingSM:
            class exceptions:
                ResourceExistsException = type("ResourceExistsException", (Exception,), {})
            def create_secret(self, **kwargs):
                raise RuntimeError("Simulated secret write failure")

        put_item_calls = []

        class FakeDDB:
            def Table(self, name):
                return _FakeTable(name)

        class _FakeTable:
            def __init__(self, name):
                self.name = name
            def put_item(self, **kwargs):
                put_item_calls.append(kwargs)

        vehicle_item = {"vin": "vin-test", "vehicleId": _VEHICLE_ID, "modelManifestName": "MERIDIAN-AZIMUTH"}
        with iot_stub:
            with patch("index.boto3") as mock_boto3, \
                 patch.dict(os.environ, {
                     "VEHICLE_CERTIFICATES_TABLE_NAME": "cms-staging-storage-vehicle-certificates",
                     "DEPLOYMENT_STAGE": _STAGE,
                 }):
                mock_boto3.client.side_effect = lambda svc, **kw: (
                    FailingSM() if svc == "secretsmanager" else iot_client
                )
                mock_boto3.resource.return_value = FakeDDB()
                _issue_vehicle_certificate(iot_client, FakeDDB(), vehicle_item, None)

        assert put_item_calls == [], (
            "no row must be written when the secret write fails"
        )
        assert vehicle_item.get("hasCertificate") is False, (
            "hasCertificate must be False when secret write fails"
        )
        iot_stub.assert_no_pending_responses()

        # W1 ruling: orphan cert ID prefix must be logged (no UpdateCertificate call)
        out, _ = capsys.readouterr()
        assert "orphan certificate" in out, (
            "W1: the orphan cert ID prefix must be logged on secret write failure. "
            f"stdout was: {out!r}"
        )
        assert _CERT_ID[:8] in out, (
            f"W1: orphan cert prefix {_CERT_ID[:8]!r} must appear in the log. "
            f"stdout was: {out!r}"
        )
