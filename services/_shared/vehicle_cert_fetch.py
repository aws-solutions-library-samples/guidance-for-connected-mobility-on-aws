"""
cert-init entry point and shared Secrets Manager reader for vehicle IoT certificates.

Secret name: cms/{stage}/vehicle-cert/{vehicleId}
Secret value (JSON): keys in _SECRET_FIELDS.

Usage as cert-init (ECS init container):
  Set env CERT_SECRET_ARN, EXPECTED_CERTIFICATE_ID, CERT_OUT_DIR, then run:
      python -m vehicle_cert_fetch   # or:  python vehicle_cert_fetch.py

Exit codes: 0 = success; 1 = any error.
Output: "certificate loaded" on success; error description on stderr.
Neither stdout nor stderr ever contain certificate material.
"""
import json
import os
import stat
import sys

import boto3
import botocore.exceptions

# Must match writer's SECRET_FIELDS in vehicle_cert_store.py (pinned by parity test T1.6).
_SECRET_FIELDS = ("certificateId", "certificatePem", "privateKey")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class CertificateUnavailable(Exception):
    """The secret could not be read (ResourceNotFoundException or AccessDenied)."""


class CertificateOutOfSync(Exception):
    """The secret's certificateId does not match expected_certificate_id."""


# ---------------------------------------------------------------------------
# Core reader
# ---------------------------------------------------------------------------

def fetch_material(sm, *, secret_arn: str, expected_certificate_id: str) -> dict:
    """
    Retrieve certificate material from Secrets Manager.

    Parameters
    ----------
    sm : boto3 secretsmanager client
    secret_arn : str
    expected_certificate_id : str  — must match the ``certificateId`` in the secret.

    Returns
    -------
    dict with keys from _SECRET_FIELDS.

    Raises
    ------
    CertificateOutOfSync    if certificateId != expected_certificate_id.
    CertificateUnavailable  on ResourceNotFoundException or AccessDeniedException.
    """
    try:
        resp = sm.get_secret_value(SecretId=secret_arn)
    except botocore.exceptions.ClientError as exc:
        code = exc.response["Error"]["Code"]
        if code in ("ResourceNotFoundException", "AccessDeniedException"):
            raise CertificateUnavailable(
                f"Cannot read secret {secret_arn!r}: {code}"
            ) from exc
        raise

    material = json.loads(resp["SecretString"])
    if material["certificateId"] != expected_certificate_id:
        raise CertificateOutOfSync(
            f"Secret certificateId={material['certificateId']!r} "
            f"!= expected={expected_certificate_id!r}"
        )
    return material


# ---------------------------------------------------------------------------
# File writer
# ---------------------------------------------------------------------------

def write_material_files(material: dict, out_dir: str) -> tuple:
    """
    Write certificate.pem and private-key.key to *out_dir* with mode 0600.

    Returns (cert_path, key_path).
    """
    os.makedirs(out_dir, exist_ok=True)
    cert_path = os.path.join(out_dir, "certificate.pem")
    key_path = os.path.join(out_dir, "private-key.key")

    for path, content in (
        (cert_path, material["certificatePem"]),
        (key_path, material["privateKey"]),
    ):
        with open(path, "w") as fh:
            fh.write(content)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)  # 0600

    return cert_path, key_path


# ---------------------------------------------------------------------------
# cert-init entry point
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    """
    cert-init entry point.

    Reads env CERT_SECRET_ARN, EXPECTED_CERTIFICATE_ID, CERT_OUT_DIR.
    Writes certificate files and exits 0, or prints an error to stderr and exits 1.
    Never prints certificate material to stdout or stderr.
    """
    try:
        secret_arn = os.environ["CERT_SECRET_ARN"]
        expected_id = os.environ["EXPECTED_CERTIFICATE_ID"]
        out_dir = os.environ["CERT_OUT_DIR"]
    except KeyError as exc:
        print(f"cert-init: missing environment variable {exc}", file=sys.stderr)
        return 1

    try:
        region = os.environ.get("AWS_REGION", "us-east-1")
        sm = boto3.client("secretsmanager", region_name=region)
        material = fetch_material(sm, secret_arn=secret_arn,
                                  expected_certificate_id=expected_id)
        write_material_files(material, out_dir)
        print("certificate loaded")
        return 0
    except CertificateOutOfSync as exc:
        print(f"cert-init: certificate out of sync: {exc}", file=sys.stderr)
        return 1
    except CertificateUnavailable as exc:
        print(f"cert-init: certificate unavailable: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"cert-init: unexpected error: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
