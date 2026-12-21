# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Writer for vehicle certificate secrets.

This is the single writer for all vehicle certificate key material in this
service. No other module may write ``certificatePem`` or ``privateKey`` into
a DynamoDB row; those fields are stored in Secrets Manager only.

Spec: `.kiro/specs/2026-10-03-cms-iot-key-delivery/spec.md` § D1, D4.

Interface contract (pinned by ``services/_shared/tests/test_vehicle_cert_field_parity.py``):
    SECRET_FIELDS must equal the field set the reader expects.
    Row callers use ``row_fields``; they never name the column keys by hand.
"""

import json
from typing import Optional

from botocore.exceptions import ClientError

# ── Constants ─────────────────────────────────────────────────────────────

SECRET_NAME_TEMPLATE = "cms/{stage}/vehicle-cert/{vehicle_id}"

# The exact JSON keys stored in every secret version.
# Pinned by test_vehicle_cert_field_parity.py.
SECRET_FIELDS = ("certificateId", "certificatePem", "privateKey")

# Row attributes that hold plaintext key material — none must appear in a row
# written through this module.
PLAINTEXT_ROW_FIELDS = (
    "certificatePem",
    "privateKey",
    "pendingCertificatePem",
    "pendingPrivateKey",
)

# Row attributes that this module writes onto a certificate row (metadata only).
ROW_METADATA_FIELDS = (
    "vehicleId",
    "vin",
    "thingName",
    "certificateId",
    "certificateArn",
    "certSecretArn",
    "certSecretCertificateId",
)

_SECRET_TAGS = [
    {"Key": "cms:purpose", "Value": "vehicle-cert"},
]


# ── Public helpers ─────────────────────────────────────────────────────────

def secret_name(stage: str, vehicle_id: str) -> str:
    """Return the canonical secret name for a vehicle's certificate material."""
    return SECRET_NAME_TEMPLATE.format(stage=stage, vehicle_id=vehicle_id)


def store_material(
    sm,
    *,
    stage: str,
    vehicle_id: str,
    certificate_id: str,
    certificate_pem: str,
    private_key: str,
) -> str:
    """Create a Secrets Manager secret, or put a new AWSCURRENT version if it exists.

    Parameters
    ----------
    sm:
        A boto3 Secrets Manager client.
    stage, vehicle_id:
        Used to form the secret name (``cms/{stage}/vehicle-cert/{vehicle_id}``).
    certificate_id, certificate_pem, private_key:
        The material to store.  ``private_key`` is never logged or returned.

    Returns
    -------
    str
        The secret ARN.

    Raises
    ------
    ClientError
        Any Secrets Manager error other than ``ResourceExistsException`` on
        ``create_secret``, or a scheduled-deletion state that blocks the put.
    """
    name = secret_name(stage, vehicle_id)
    secret_string = json.dumps(
        {
            "certificateId": certificate_id,
            "certificatePem": certificate_pem,
            "privateKey": private_key,
        },
        separators=(",", ":"),
    )

    # Tag list: stage tag added here so ``stage`` is always the authoritative source.
    tags = [{"Key": "cms:stage", "Value": stage}] + _SECRET_TAGS

    try:
        resp = sm.create_secret(
            Name=name,
            SecretString=secret_string,
            Tags=tags,
        )
        return resp["ARN"]
    except sm.exceptions.ResourceExistsException:
        pass
    except ClientError as exc:
        # Surface any non-existence error immediately.
        raise

    # Secret already exists: put a new AWSCURRENT version.
    # ``tag_resource`` is idempotent for existing keys.
    desc = sm.describe_secret(SecretId=name)
    arn = desc["ARN"]

    # A secret scheduled for deletion cannot accept new versions; the caller
    # must restore it first.  Re-raise so the caller decides.
    if desc.get("DeletedDate") is not None:
        raise ClientError(
            {
                "Error": {
                    "Code": "InvalidRequestException",
                    "Message": (
                        f"Secret {name!r} is scheduled for deletion; "
                        "restore it before writing a new version"
                    ),
                }
            },
            "PutSecretValue",
        )

    sm.put_secret_value(
        SecretId=arn,
        SecretString=secret_string,
    )
    # Ensure tags are current even on an existing secret.
    sm.tag_resource(SecretId=arn, Tags=tags)
    return arn


def row_fields(secret_arn: str, certificate_id: str) -> dict:
    """Return the DynamoDB attributes that record a secret's location.

    The caller merges this dict into their ``UpdateExpression``; it never
    contains key material.

    Returns
    -------
    dict
        ``{'certSecretArn': <arn>, 'certSecretCertificateId': <cert-id>}``
    """
    return {
        "certSecretArn": secret_arn,
        "certSecretCertificateId": certificate_id,
    }
