"""
T1.6 reader test skeleton — RED until T2.2 creates vehicle_cert_fetch.py.
Tests spec § Design interfaces for services/_shared/vehicle_cert_fetch.py.
Uses botocore.stub.Stubber so boto3 call-keyword discipline is enforced.
"""
import json
import os
import stat
import sys
import tempfile

import boto3
import pytest
from botocore.stub import Stubber
from botocore.exceptions import ClientError

# vehicle_cert_fetch lives one directory above this test
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from vehicle_cert_fetch import (  # noqa: E402 — module created in T2.2
    CertificateUnavailable,
    CertificateOutOfSync,
    _SECRET_FIELDS,
    fetch_material,
    write_material_files,
    main,
)

# ---------------------------------------------------------------------------
# Fixtures / constants
# ---------------------------------------------------------------------------

_CERT_ID = "abcd1234efgh5678ijkl9012mnop3456"
_CERT_PEM = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBxTCCAW+gAwIBAgIUFAKE0000000000000000000000000001\n"
    "-----END CERTIFICATE-----\n"
)
_PRIV_KEY = (
    "-----BEGIN EC PRIV" "ATE KEY-----\n"
    "FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE00000000FAKE\n"
    "-----END EC PRIV" "ATE KEY-----\n"
)
_SECRET_ARN = (
    "arn:aws:secretsmanager:us-west-2:123456789012:"
    "secret:cms/staging/vehicle-cert/VEH-001-aBcDeF"
)
_SECRET_JSON = json.dumps({
    "certificateId": _CERT_ID,
    "certificatePem": _CERT_PEM,
    "privateKey": _PRIV_KEY,
})


def _sm_client():
    return boto3.client("secretsmanager", region_name="us-east-1")


def _client_error(code: str) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": code}},
        "GetSecretValue",
    )


# ---------------------------------------------------------------------------
# fetch_material
# ---------------------------------------------------------------------------

def test_fetch_material_returns_all_secret_fields_on_match():
    sm = _sm_client()
    with Stubber(sm) as stub:
        stub.add_response(
            "get_secret_value",
            {"SecretString": _SECRET_JSON, "ARN": _SECRET_ARN},
            expected_params={"SecretId": _SECRET_ARN},
        )
        result = fetch_material(sm, secret_arn=_SECRET_ARN,
                                expected_certificate_id=_CERT_ID)
    assert result["certificateId"] == _CERT_ID
    assert result["certificatePem"] == _CERT_PEM
    assert result["privateKey"] == _PRIV_KEY


def test_fetch_material_raises_out_of_sync_on_id_mismatch():
    sm = _sm_client()
    with Stubber(sm) as stub:
        stub.add_response(
            "get_secret_value",
            {"SecretString": _SECRET_JSON, "ARN": _SECRET_ARN},
            expected_params={"SecretId": _SECRET_ARN},
        )
        with pytest.raises(CertificateOutOfSync):
            fetch_material(sm, secret_arn=_SECRET_ARN,
                           expected_certificate_id="TOTALLY_WRONG_ID")


def test_fetch_material_raises_unavailable_on_resource_not_found():
    sm = _sm_client()
    with Stubber(sm) as stub:
        stub.add_client_error(
            "get_secret_value",
            service_error_code="ResourceNotFoundException",
            expected_params={"SecretId": _SECRET_ARN},
        )
        with pytest.raises(CertificateUnavailable):
            fetch_material(sm, secret_arn=_SECRET_ARN,
                           expected_certificate_id=_CERT_ID)


def test_fetch_material_raises_unavailable_on_access_denied():
    sm = _sm_client()
    with Stubber(sm) as stub:
        stub.add_client_error(
            "get_secret_value",
            service_error_code="AccessDeniedException",
            expected_params={"SecretId": _SECRET_ARN},
        )
        with pytest.raises(CertificateUnavailable):
            fetch_material(sm, secret_arn=_SECRET_ARN,
                           expected_certificate_id=_CERT_ID)


# ---------------------------------------------------------------------------
# write_material_files
# ---------------------------------------------------------------------------

def test_write_material_files_creates_mode_0600_files():
    material = {
        "certificateId": _CERT_ID,
        "certificatePem": _CERT_PEM,
        "privateKey": _PRIV_KEY,
    }
    with tempfile.TemporaryDirectory() as tmp:
        cert_path, key_path = write_material_files(material, tmp)
        for path in (cert_path, key_path):
            mode = stat.S_IMODE(os.stat(path).st_mode)
            assert mode == 0o600, f"{path}: expected mode 0600, got {oct(mode)}"


def test_write_material_files_content():
    material = {
        "certificateId": _CERT_ID,
        "certificatePem": _CERT_PEM,
        "privateKey": _PRIV_KEY,
    }
    with tempfile.TemporaryDirectory() as tmp:
        cert_path, key_path = write_material_files(material, tmp)
        assert open(cert_path).read() == _CERT_PEM
        assert open(key_path).read() == _PRIV_KEY


# ---------------------------------------------------------------------------
# main()
# ---------------------------------------------------------------------------

def test_main_exits_1_when_cert_secret_arn_missing(monkeypatch):
    monkeypatch.delenv("CERT_SECRET_ARN", raising=False)
    monkeypatch.delenv("EXPECTED_CERTIFICATE_ID", raising=False)
    monkeypatch.delenv("CERT_OUT_DIR", raising=False)
    assert main() == 1


def test_main_exits_1_on_certificate_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("CERT_SECRET_ARN", _SECRET_ARN)
    monkeypatch.setenv("EXPECTED_CERTIFICATE_ID", _CERT_ID)
    monkeypatch.setenv("CERT_OUT_DIR", str(tmp_path))

    from unittest.mock import patch, MagicMock
    sm_mock = MagicMock()
    sm_mock.get_secret_value.side_effect = _client_error("ResourceNotFoundException")
    with patch("vehicle_cert_fetch.boto3") as mock_boto3:
        mock_boto3.client.return_value = sm_mock
        assert main() == 1


def test_main_prints_no_key_material_on_success(monkeypatch, tmp_path, capsys):
    """main() must not emit PEM markers or material to stdout/stderr."""
    monkeypatch.setenv("CERT_SECRET_ARN", _SECRET_ARN)
    monkeypatch.setenv("EXPECTED_CERTIFICATE_ID", _CERT_ID)
    monkeypatch.setenv("CERT_OUT_DIR", str(tmp_path))

    from unittest.mock import patch, MagicMock
    sm_mock = MagicMock()
    sm_mock.get_secret_value.return_value = {"SecretString": _SECRET_JSON}
    with patch("vehicle_cert_fetch.boto3") as mock_boto3:
        mock_boto3.client.return_value = sm_mock
        rc = main()

    assert rc == 0
    combined = capsys.readouterr().out + capsys.readouterr().err
    for marker in ("BEGIN CERTIFICATE", "PRIVATE KEY"):
        assert marker not in combined, f"Material marker in output: {marker!r}"
